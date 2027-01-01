"""Loopback only, disposable actual manager + worker with separate process restarts."""

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from shard_probe import config, csv_bytes, env, need, put, rows, sha, source_ok


def serve(role, source, wd, fd, iteration):
    import uvicorn

    imports = source_ok(source)
    if role == "mgr":
        from tram.api.app import create_app

        app = create_app()
    else:
        from tram.agent.server import create_worker_app
        from tram.connectors.local.source import LocalSource

        original = LocalSource.ack

        def observe(self, meta, reason):
            result = original(self, meta, reason)
            with (wd / f"ack-{iteration}.jsonl").open("a") as f:
                print(json.dumps([meta["source_filename"], str(reason)]), file=f)
            return result

        LocalSource.ack = observe
        app = create_worker_app(worker_id="shard-worker")
    put(wd / f"{role}-{iteration}-id.json", {"pid": os.getpid(), "imports": imports})
    sock = socket.socket(fileno=fd)
    need(sock.getsockname()[0] == "127.0.0.1", "loopback only")
    try:
        uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False)).run(
            sockets=[sock]
        )
    finally:
        sock.close()


@contextmanager
def service(role, source, wd, sock, e, it):
    with (wd / f"{role}-{it}.log").open("x") as log:
        p = subprocess.Popen(
            [
                sys.executable,
                "-s",
                "-B",
                __file__,
                role,
                str(source),
                str(wd),
                str(sock.fileno()),
                str(it),
            ],
            env=e,
            cwd=wd,
            pass_fds=(sock.fileno(),),
            start_new_session=True,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield p
        finally:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                raise ValueError(f"{role} shutdown timeout")
            need(p.returncode in (0, -signal.SIGTERM), f"{role} exit {p.returncode}")


def wait(f, procs, label, seconds=45):
    import httpx

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        need(all(p.poll() is None for p in procs), label + " service exited")
        try:
            v = f()
            if v:
                return v
        except (httpx.TransportError, sqlite3.OperationalError):
            pass
        time.sleep(0.5)
    raise ValueError("timeout: " + label)


def select(file, sql, args=()):
    with sqlite3.connect(file.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute(sql, args)]


def run_deployed(source, wd, old, evidence):
    import httpx

    wd.mkdir()
    configs = {}
    for n in (1, 2):
        for minimum in (90, 120):
            name = f"g02-{n}-{minimum}"
            w = wd / name
            (w / "in").mkdir(parents=True)
            (w / "in" / (name + ".ndjson")).write_bytes(rows())
            configs[name] = (n, minimum, config(w, name, n, minimum, tracker=True))
    (wd / "empty").mkdir()
    receipts = []
    for it in (1, 2):
        with ExitStack() as st:
            socks = [st.enter_context(socket.socket()) for _ in range(2)]
            for s in socks:
                s.bind(("127.0.0.1", 0))
            worker, mgr = [f"http://127.0.0.1:{s.getsockname()[1]}" for s in socks]
            e = env(source, wd)
            e.update(
                TRAM_MANAGER_URL=mgr,
                TRAM_WORKER_URLS=worker,
                TRAM_WORKER_JOURNAL_PATH=str(wd / "journal.sqlite"),
                TRAM_DB_URL="sqlite:///" + str(wd / "manager.sqlite"),
                TRAM_STATS_INTERVAL="1",
                TRAM_PIPELINE_DIR=str(wd / "empty"),
                TRAM_RELOAD_ON_START="false",
                TRAM_WATCH_PIPELINES="false",
                TRAM_WORKER_LEGACY_ADMIT="off",
                TRAM_HA_ENABLED="0",
                TRAM_QUEUE_MANUAL_RUNS="0",
                TRAM_OTEL_ENDPOINT="",
                TRAM_API_KEY="",
                TRAM_AUTH_USERS="",
            )
            client = st.enter_context(httpx.Client(trust_env=False, timeout=4))
            mp = st.enter_context(
                service("mgr", source, wd, socks[1], {**e, "TRAM_MODE": "manager"}, it)
            )
            wp = st.enter_context(
                service("worker", source, wd, socks[0], {**e, "TRAM_MODE": "worker"}, it)
            )
            wait(
                lambda: client.get(worker + "/agent/health").status_code == 200,
                [wp],
                "worker ready",
            )
            wait(
                lambda: (
                    client.get(mgr + "/api/ready").json().get("cluster", "").endswith("1/1 workers")
                ),
                [wp, mp],
                "manager ready",
            )
            wid = json.loads((wd / f"worker-{it}-id.json").read_text())
            mid = json.loads((wd / f"mgr-{it}-id.json").read_text())
            need(
                wid["pid"] == wp.pid and mid["pid"] == mp.pid and mp.pid != wp.pid,
                "wrong manager/worker process",
            )
            session = client.get(worker + "/agent/status").json()["worker_session"]
            if it == 2:
                need(session != receipts[0]["session"], "worker not restarted")
            for name, (n, minimum, cfg) in configs.items():
                op = client.get(mgr + "/api/pipelines/" + name)
                if op.status_code == 404:
                    op = client.post(
                        mgr + "/api/pipelines",
                        content=json.dumps(cfg),
                        headers={"Content-Type": "text/plain"},
                    )
                    need(op.status_code == 201, "save rejected: " + op.text[:400])
                else:
                    need(it == 2 and op.status_code == 200, "unexpected existing pipeline")
                op = client.post(mgr + "/api/pipelines/" + name + "/run")
                need(op.status_code == 202, "dispatch rejected: " + op.text[:400])
                rid = op.json()["run_id"]

                def completed():
                    # Watch our isolated local ledger instead of hammering a
                    # rate-limited UI endpoint. Read the public history after commit.
                    if not select(
                        wd / "manager.sqlite",
                        "select run_id from execution_attempts where run_id=? and state='terminal'",
                        (rid,),
                    ):
                        return None
                    h = client.get(mgr + "/api/runs", params={"pipeline": name, "limit": 10})
                    h.raise_for_status()
                    items = h.json()
                    if isinstance(items, dict):
                        items = items.get("runs", items.get("items", []))
                    return next(
                        (
                            x
                            for x in items
                            if x["run_id"] == rid
                            and x["status"] in ("success", "failed", "partial")
                        ),
                        None,
                    )

                hist = wait(completed, [wp, mp], "manager history")
                reread = old and n == 1 and minimum == 120
                want_in = 120 if it == 1 or reread else 0
                want_out = 120 - minimum if it == 1 else 0
                need(
                    (hist["status"], hist["records_in"], hist["records_out"])
                    == ("success", want_in, want_out),
                    f"wrong history {name}/{it}: {hist}",
                )
                database = wd / "manager.sqlite"
                attempts = select(
                    database,
                    "select attempt_id,run_id,pipeline_name,worker_id,state from execution_attempts where run_id=?",
                    (rid,),
                )
                need(
                    len(attempts) == 1
                    and attempts[0]["state"] == "terminal"
                    and attempts[0]["worker_id"] == "shard-worker",
                    "terminal attempt mismatch",
                )
                aid = attempts[0]["attempt_id"]

                def journal():
                    j = select(
                        wd / "journal.sqlite",
                        "select attempt_id,run_id,acked,result_json from completions where attempt_id=?",
                        (aid,),
                    )
                    return j[0] if len(j) == 1 and j[0]["acked"] else None

                j = wait(journal, [wp, mp], "worker acked completion")
                result = json.loads(j.pop("result_json"))
                need(
                    j["run_id"] == rid
                    and (result["status"], result["records_in"], result["records_out"])
                    == ("success", want_in, want_out),
                    "journal/result mismatch",
                )
                marks = select(
                    database,
                    "select source_key,filepath from processed_files where pipeline_name=?",
                    (name,),
                )
                cps = select(
                    database,
                    "select run_id,attempt_id,sink_receipts from delivery_checkpoints where pipeline_name=?",
                    (name,),
                )
                f = wd / name / "in" / (name + ".ndjson")
                need(
                    f.read_bytes() == rows()
                    and marks
                    == (
                        []
                        if reread
                        else [{"source_key": "local:" + str(f.parent), "filepath": str(f)}]
                    ),
                    "wrong tracker state",
                )
                need(len(cps) == int(minimum == 90), "wrong delivery checkpoint count")
                if cps:
                    first = next((r for r in receipts if r["name"] == name), None)
                    need(
                        cps[0]["run_id"] == (first["run_id"] if first else rid)
                        and cps[0]["attempt_id"]
                        == (first["attempt"]["attempt_id"] if first else aid),
                        "checkpoint identity drift",
                    )
                    sr = json.loads(cps[0]["sink_receipts"])
                    need(len(sr) == 1 and sr[0]["confirmed"], "positive strict receipt missing")
                out = wd / name / "out"
                files = sorted(out.rglob("*")) if out.exists() else []
                expected = out / (f.name + ".csv")
                need(files == ([expected] if minimum == 90 else []), "unexpected output files")
                if files:
                    need(
                        expected.read_bytes() == csv_bytes(range(90, 120)),
                        "deployed output mismatch",
                    )
                ackfile = wd / f"ack-{it}.jsonl"
                acks = [
                    json.loads(line)[1]
                    for line in (ackfile.read_text().splitlines() if ackfile.exists() else [])
                    if json.loads(line)[0] == f.name
                ]
                expected_acks = (
                    [] if it == 2 or reread else ["delivered" if minimum == 90 else "filtered"]
                )
                need(acks == expected_acks, "unexpected source dispositions")
                receipts.append(
                    {
                        "iteration": it,
                        "name": name,
                        "run_id": rid,
                        "session": session,
                        "processes": [mid, wid],
                        "attempt": attempts[0],
                        "journal": j,
                        "counts": [want_in, want_out],
                        "acks": acks,
                        "marks": marks,
                        "checkpoints": cps,
                        "csv_sha": sha(expected.read_bytes()) if files else None,
                        "source_sha": sha(f.read_bytes()),
                    }
                )
                # Persist completed cases even if a later restart/control fails.
                with evidence.with_suffix(".jsonl").open("a") as log:
                    print(json.dumps(receipts[-1], sort_keys=True), file=log)
            need(
                select(wd / "journal.sqlite", "select count(*) as n from outbox") == [{"n": 0}],
                "completion outbox not drained",
            )
    put(evidence, receipts)


if __name__ == "__main__":
    serve(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]))
