"""Independent Local disk consumer and real loopback diagnostics.

Only equal-work cases have paired timing. Anchor's known old red is *exact*
and separate; any other failure (including a changed old-red witness) fails.
"""

import json
import os
import random
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

from guard import PIN, TREE, canon, digest, git, need
from nlocal_worker import CLOCK, LEGACY, REQUIRED_RECEIPT, RUN_ID, SAFE, check_imports

HERE = Path(__file__).resolve().parent
TEST = "tests/unit/test_rest_local_part_identity.py"
TIMED = [
    ("equal-work", 42),
    ("equal-work", 143),
    ("equal-work", 1143),
    ("explicit-safe", 42),
    ("nonpaged-json", 42),
    ("paged-ndjson", 42),
]


def put(path, value):
    with path.open("x") as f:
        json.dump(value, f, sort_keys=True, indent=2)


def env_for(w):
    return {
        "HOME": str(w),
        "TMPDIR": str(w),
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
        "TZ": "UTC",
        "LC_ALL": "C.UTF-8",
        "PYTHONHASHSEED": "42",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "TRAM_LOG_LEVEL": "WARNING",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        req = urlsplit(self.path)
        q = parse_qs(req.query)
        if req.path != "/rows" or set(q) - {"offset", "limit"}:
            self.send_error(400, "unexpected synthetic request")
            return
        offset = int(q.get("offset", ["0"])[0])
        limit = int(q.get("limit", ["5"])[0])
        ids = self.server.ids[offset : offset + limit]
        b = canon([{"id": i} for i in ids])
        with self.server.lock:
            self.server.trace.append({"offset": offset, "limit": limit, "ids": ids, "status": 200})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


@contextmanager
def fixture(ids):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    server.ids = ids
    server.trace = []
    server.lock = threading.Lock()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/rows", server.trace
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        need(not thread.is_alive(), "fixture thread leaked")


def process(source, w, mode, timeout):
    samples = []
    with (w / "child.log").open("x") as log:
        start = time.perf_counter_ns()
        p = subprocess.Popen(
            [
                sys.executable,
                "-s",
                "-B",
                str(HERE / "nlocal_worker.py"),
                mode,
                str(source),
                str(w),
            ],
            cwd=w,
            env=env_for(w),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            while p.poll() is None:
                delta = time.perf_counter_ns() - start
                need(delta < timeout * 1_000_000_000, "N-LOCAL subprocess timeout")
                try:
                    s = Path(f"/proc/{p.pid}/smaps_rollup").read_text()
                    m = re.search(r"^Pss:\s+(\d+) kB", s, re.M)
                    if m:
                        samples.append([delta, int(m.group(1))])
                except (FileNotFoundError, ProcessLookupError):
                    pass
                time.sleep(0.025)
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
        wall = time.perf_counter_ns() - start
    need(
        p.returncode == 0,
        f"N-LOCAL {mode} returned {p.returncode}: " + (w / "child.log").read_text()[-2200:],
    )
    need(samples, "no own-process PSS samples")
    return {"wall_ns_incl_poll": wall, "self_pss_samples_ns_KiB": samples}


def ref(source):
    return {
        "commit": git(source, "rev-parse", "HEAD"),
        "tree": git(source, "rev-parse", "HEAD^{tree}"),
    }


def config(url, dest, profile, template, name="nlocal"):
    sink = {"type": "local", "path": str(dest)}
    if template == "safe":
        sink["filename_template"] = SAFE
    elif template == "legacy":
        sink["filename_template"] = LEGACY
    else:
        need(template == "omitted", "unknown template")
    return {
        "name": name,
        "enabled": False,
        "schedule": {"type": "manual"},
        "source": {
            "type": "rest",
            "url": url,
            "paginate": profile != "nonpaged-json",
            "page_size": 2,
        },
        "serializer_in": {"type": "json"},
        "serializer_out": {"type": "ndjson" if profile == "paged-ndjson" else "json"},
        "sinks": [sink],
    }


def expected_files(ids, profile, template, name="nlocal", runid=RUN_ID):
    legacy = name + "_20310203T040506.bin"
    pages = [ids[0:2], ids[2:4], ids[4:5]]
    if profile == "nonpaged-json":
        return {legacy: canon([{"id": i} for i in ids])}
    if profile == "paged-ndjson":
        return {legacy: b"".join(canon({"id": i}) + b"\n" for i in ids)}
    if template == "legacy":
        return {legacy: canon([{"id": ids[-1]}])}
    return {
        f"{name}_{runid}_{j:05d}.bin": canon([{"id": i} for i in page])
        for j, page in enumerate(pages, 1)
    }


def disk_check(dest, expected, profile):
    got = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*"))
    need(got == sorted(expected), "wrong file identities: " + str(got))
    records = []
    out = []
    for name in got:
        p = dest / name
        need(p.is_file() and not p.is_symlink(), "nonregular output")
        data = p.read_bytes()
        need(data == expected[name], "byte mismatch: " + name)
        rr = (
            [json.loads(line) for line in data.splitlines()]
            if profile == "paged-ndjson"
            else json.loads(data)
        )
        records.extend(rr)
        out.append(
            {"name": name, "bytes": len(data), "sha256": digest(data), "ids": [r["id"] for r in rr]}
        )
    return {
        "files": out,
        "visible_ids": [r["id"] for r in records],
        "bytes": sum(x["bytes"] for x in out),
        "typed_sha256": digest(canon(records)),
    }


def trial(source, workroot, profile, seed, template, expected_template):
    # Keep the original 42 fixture exactly IDs 0..4 and vary input order
    # independently for confirmation seeds. All have equal encoded bytes.
    ids = list(range(5)) if seed == 42 else random.Random(seed).sample(range(5), 5)
    with tempfile.TemporaryDirectory(dir=workroot) as td:
        w = Path(td)
        dest = w / "out"
        profile_real = (
            "paged-json"
            if profile
            in {
                "old-red",
                "candidate-green",
                "legacy-explicit-control",
                "equal-work",
                "explicit-safe",
            }
            else profile
        )
        with fixture(ids) as (url, trace):
            cfg = config(url, dest, profile_real, template)
            (w / "pipeline.yml").write_text(json.dumps(cfg))
            resources = process(source, w, "cli", 45)
        ev = json.loads((w / "worker.json").read_bytes())
        receipt = ev["batch"]
        need(
            receipt
            == {
                "status": "success",
                "in": 5,
                "out": 5,
                "skipped": 0,
                "failed": 0,
                "error": None,
                "errors": [],
            },
            "reported batch mismatch",
        )
        need(
            ev["receipts"] == [REQUIRED_RECEIPT] * (2 if profile_real == "nonpaged-json" else 1),
            "confirmed Local receipt absent or duplicated",
        )
        need(
            ev["effective_template"]
            == (
                LEGACY
                if expected_template == "legacy"
                or profile_real in {"nonpaged-json", "paged-ndjson"}
                else SAFE
            ),
            "unexpected effective template",
        )
        expected = expected_files(ids, profile_real, expected_template)
        consumer = disk_check(dest, expected, profile_real)
        need(ev["entry_ns"] > 0 and ev["self_rss_highwater_KiB"] > 0, "missing timings/resources")
        need(
            [e["ids"] for e in trace]
            == ([ids] if profile_real == "nonpaged-json" else [ids[:2], ids[2:4], ids[4:]]),
            "unexpected HTTP input/offset sequence",
        )
        if profile_real == "paged-json":
            need(
                len(ev["writes"]) == 3 and sum(x["bytes"] for x in ev["writes"]) == 48,
                "wrong number/bytes of page writes",
            )
            # Validate write sequence independently of surviving files.
            pages = [ids[:2], ids[2:4], ids[4:]]
            need(
                [x["sha256"] for x in ev["writes"]]
                == [digest(canon([{"id": i} for i in p])) for p in pages],
                "wrong per-page writes",
            )
        expected_rows = (
            ids[-1:] if expected_template == "legacy" and profile_real == "paged-json" else ids
        )
        need(consumer["visible_ids"] == expected_rows, "consumer order/drop")
        if profile in {"old-red", "legacy-explicit-control"}:
            need(consumer["bytes"] == 10 and len(consumer["files"]) == 1, "anchor old-red drift")
        elif profile == "candidate-green":
            need(
                consumer["bytes"] == 48 and len(consumer["files"]) == 3,
                "candidate green not established",
            )
        return {
            **ev,
            **resources,
            **ref(source),
            "seed": seed,
            "profile": profile,
            "template": template,
            "expected_fixture_ids": ids,
            "fixture_sha256": digest(canon([{"id": i} for i in ids])),
            "requests": trace,
            "consumer": consumer,
        }


def summary(values):
    m = statistics.median(values)
    return {"median_ns": m, "MAD_ns": statistics.median(abs(x - m) for x in values)}


def pair_modes(profile):
    if profile == "equal-work":
        return {"A": ("safe", "safe"), "B": ("omitted", "safe")}
    if profile == "explicit-safe":
        return {"A": ("safe", "safe"), "B": ("safe", "safe")}
    return {"A": ("omitted", "legacy"), "B": ("omitted", "legacy")}


def focused(candidate, evidence, workroot):
    with tempfile.TemporaryDirectory(dir=workroot) as d:
        w = Path(d)
        try:
            process(candidate, w, "tests", 240)
        finally:
            for src, name in (
                (w / "child.log", "nlocal-focused.log"),
                (w / "tests.xml", "nlocal-focused.xml"),
            ):
                if src.exists():
                    (evidence / name).write_bytes(src.read_bytes())
        root = ET.parse(w / "tests.xml").getroot()
        cases = root.findall(".//testcase")
        need(
            len(cases) == 58 and len({(c.get("classname"), c.get("name")) for c in cases}) == 58,
            "missing or duplicate focused tests",
        )
        need(
            not any(
                c.findall("skipped") + c.findall("failure") + c.findall("error") for c in cases
            ),
            "focused test skipped or failed",
        )
        put(
            evidence / "nlocal-focused.json",
            {
                "source": ref(candidate),
                "pass": len(cases),
                "skip": 0,
                "fail": 0,
                "xml_sha256": digest((w / "tests.xml").read_bytes()),
            },
        )


def manager_witness(root, w):
    """Actual manager+worker HTTP callback/SQLite journal, isolated same process.
    Only filename clock is pinned. No deployed/cluster performance claim.
    """
    import sqlite3

    import httpx
    import uvicorn
    import yaml

    from tram.agent.journal import WorkerJournal
    from tram.agent.server import create_worker_app
    from tram.api.app import create_app
    from tram.core.config import AppConfig

    def endpoint():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        return s

    ws, ms = endpoint(), endpoint()
    wurl, murl = [f"http://127.0.0.1:{s.getsockname()[1]}" for s in (ws, ms)]
    from tram.connectors import file_sink_common as common

    common.utc_now = lambda: CLOCK
    (w / "empty").mkdir()
    os.environ.update(
        TRAM_MODE="manager",
        TRAM_DB_URL="sqlite:///" + str(w / "manager.sqlite"),
        TRAM_MANAGER_URL=murl,
        TRAM_WORKER_URLS=wurl,
        TRAM_STATS_INTERVAL="1",
        TRAM_PIPELINE_DIR=str(w / "empty"),
        TRAM_RELOAD_ON_START="false",
        TRAM_WATCH_PIPELINES="false",
        TRAM_WORKER_LEGACY_ADMIT="auto",
        TRAM_HA_ENABLED="0",
        TRAM_QUEUE_MANUAL_RUNS="0",
        TRAM_OTEL_ENDPOINT="",
        TRAM_API_KEY="",
        TRAM_AUTH_USERS="",
    )
    servers = []
    cases = {}

    def start(app, sock):
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=sock.getsockname()[1], log_level="warning")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        servers.append((server, thread))
        until = time.monotonic() + 25
        while not server.started:
            need(time.monotonic() < until and thread.is_alive(), "manager/worker failed start")
            time.sleep(0.05)

    with fixture(list(range(5))) as (url, trace):
        try:
            worker = create_worker_app(
                worker_id="nlocal-dev-worker",
                manager_url=murl,
                stats_interval=1,
                journal=WorkerJournal(str(w / "worker.sqlite")),
            )
            start(worker, ws)
            mgr = create_app(AppConfig.from_env())
            start(mgr, ms)
            with httpx.Client(trust_env=False, timeout=10) as client:
                until = time.monotonic() + 45
                while not mgr.state.worker_pool.healthy_workers():
                    need(time.monotonic() < until, "worker not healthy")
                    time.sleep(0.2)
                for label in ("omitted", "legacy", "safe"):
                    name = "nlocal-" + label
                    raw = yaml.safe_dump(config(url, w / label, "paged-json", label, name))
                    response = client.post(
                        murl + "/api/pipelines", content=raw, headers={"Content-Type": "text/plain"}
                    )
                    need(response.status_code == 201, "manager save rejected")
                    stored = mgr.state.controller.get(name)
                    need(raw == stored.yaml_text, "raw persisted config changed")
                    trig = client.post(murl + "/api/pipelines/" + name + "/run")
                    need(trig.status_code == 202, "run dispatch rejected")
                    runid = trig.json()["run_id"]
                    until = time.monotonic() + 35
                    hist = None
                    while time.monotonic() < until:
                        response = client.get(
                            murl + "/api/runs", params={"pipeline": name, "limit": 50}
                        )
                        need(response.status_code == 200, "history read rejected")
                        x = response.json()
                        items = x if isinstance(x, list) else x.get("runs", x.get("items", []))
                        hist = next(
                            (
                                h
                                for h in items
                                if h.get("run_id") == runid
                                and h.get("status") in ("success", "partial", "failed")
                            ),
                            None,
                        )
                        if hist is not None:
                            break
                        time.sleep(0.15)
                    need(
                        hist and hist["status"] == "success" and hist["records_out"] == 5,
                        "no expected completed run",
                    )
                    cases[label] = {
                        "run_id": runid,
                        "name": name,
                        "raw_yaml_retained": True,
                        "raw_sha256": digest(raw.encode()),
                        "effective_template": stored.config.sinks[0].filename_template,
                        "manager_status": hist["status"],
                        "records_out": hist["records_out"],
                    }
        finally:
            for server, thread in reversed(servers):
                server.should_exit = True
                thread.join(15)
                need(not thread.is_alive(), "HTTP worker shutdown failed")
            for s in (ms, ws):
                s.close()
    with sqlite3.connect((w / "manager.sqlite").as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        attempts = [
            dict(x)
            for x in conn.execute(
                "SELECT attempt_id,run_id,pipeline_name,worker_id,state FROM execution_attempts ORDER BY pipeline_name"
            )
        ]
    with sqlite3.connect((w / "worker.sqlite").as_uri() + "?mode=ro", uri=True) as conn:
        completions = [x[0] for x in conn.execute("SELECT attempt_id FROM completions")]
    need(
        len(attempts) == len(completions) == 3
        and {a["attempt_id"] for a in attempts} == set(completions)
        and {a["run_id"] for a in attempts} == {h["run_id"] for h in cases.values()}
        and all(
            a["worker_id"] == "nlocal-dev-worker" and a["state"] == "terminal" for a in attempts
        ),
        "dispatch and durable completion mismatch",
    )
    put(
        w / "manager.json",
        {
            "cases": cases,
            "manager_attempts": attempts,
            "worker_completed": completions,
            "requests": trace,
            "imports": check_imports(root),
        },
    )


def manager(source, evidence, workroot, side):
    with tempfile.TemporaryDirectory(dir=workroot) as d:
        w = Path(d)
        try:
            process(source, w, "manager", 180)
        finally:
            if (w / "child.log").exists():
                (evidence / f"nlocal-manager-{side}.log").write_bytes(
                    (w / "child.log").read_bytes()
                )
        ev = json.loads((w / "manager.json").read_bytes())
        need(set(ev["cases"]) == {"omitted", "legacy", "safe"}, "missing manager control")
        for label, h in ev["cases"].items():
            expected = (
                "legacy"
                if label == "legacy" or (label == "omitted" and side == "anchor")
                else "safe"
            )
            need(
                h["effective_template"] == (LEGACY if expected == "legacy" else SAFE),
                "wrong manager template",
            )
            h["consumer"] = disk_check(
                w / label,
                expected_files(list(range(5)), "paged-json", expected, h["name"], h["run_id"]),
                "paged-json",
            )
            need(
                h["consumer"]["visible_ids"] == ([4] if expected == "legacy" else list(range(5))),
                "wrong manager survivor",
            )
        need(
            [x["ids"] for x in ev["requests"]] == [[0, 1], [2, 3], [4]] * 3,
            "unexpected manager HTTP page content/order",
        )
        put(evidence / f"nlocal-manager-{side}.json", {"source": ref(source), **ev})


def run(baseline, candidate, anchor, evidence, workroot, context):
    need(ref(anchor) == {"commit": PIN, "tree": TREE}, "wrong old-red anchor")
    need(
        ref(candidate) == {"commit": context["merge"], "tree": context["candidate_tree"]},
        "wrong candidate",
    )
    need(
        ref(baseline) == {"commit": context["baseline"], "tree": context["baseline_tree"]},
        "wrong comparison",
    )
    # Prove original defect exactly; never include this unequal work in ratios.
    raw = evidence / "nlocal-raw.jsonl"
    with raw.open("x") as log:

        def record(x):
            log.write(json.dumps(x, sort_keys=True) + "\n")
            log.flush()

        def measured_trial(source, profile, seed, template, expected, labels):
            try:
                v = trial(source, workroot, profile, seed, template, expected)
            except Exception as exc:
                record(
                    {
                        "failure": str(exc),
                        "profile": profile,
                        "seed": seed,
                        "source": ref(source),
                        **labels,
                    }
                )
                raise
            record({**labels, **v})
            return v

        for side, path, p, tmpl, expected in (
            ("anchor", anchor, "old-red", "omitted", "legacy"),
            ("candidate", candidate, "candidate-green", "omitted", "safe"),
            ("candidate", candidate, "legacy-explicit-control", "legacy", "legacy"),
        ):
            measured_trial(
                path, p, 42, tmpl, expected, {"comparison": "correctness-only", "side": side}
            )
        # Fast focused and manager gates before consuming paired runner time.
        focused(candidate, evidence, workroot)
        manager(anchor, evidence, workroot, "anchor")
        manager(candidate, evidence, workroot, "candidate")
        reports = {}

        def study(profile, seed, ident):
            pair = {}
            seen = None
            for i in range(8):
                for side in "AB" if i % 2 == 0 else "BA":
                    template, expect = pair_modes(profile)[side]
                    x = measured_trial(
                        baseline if side == "A" else candidate,
                        profile,
                        seed,
                        template,
                        expect,
                        {
                            "comparison": "equivalent-success-only",
                            "study": ident,
                            "side": side,
                            "pair": i,
                            "phase": "warmup" if not i else "measured",
                        },
                    )
                    obs = {
                        "consumer": x["consumer"],
                        "batch": x["batch"],
                        "receipts": x["receipts"],
                        "fixture": x["fixture_sha256"],
                        "requests": x["requests"],
                        "versions": x["versions"],
                    }
                    if seen is None:
                        seen = obs
                    need(seen == obs, "unequal work; do not report ratios")
                    if i:
                        pair.setdefault(i, {})[side] = x
            need(
                set(pair) == set(range(1, 8)) and all(set(p) == {"A", "B"} for p in pair.values()),
                "incomplete pairs",
            )
            a = [p["A"]["entry_ns"] for p in pair.values()]
            b = [p["B"]["entry_ns"] for p in pair.values()]
            ab = statistics.median(x / y for x, y in zip(a, b, strict=True))
            ba = statistics.median(y / x for x, y in zip(a, b, strict=True))
            memory = {}
            for side in "AB":
                samples = [p[side] for p in pair.values()]
                memory[side] = {
                    "self_rss_highwater_median_KiB": statistics.median(
                        x["self_rss_highwater_KiB"] for x in samples
                    ),
                    "median_sampled_self_pss_peak_KiB": statistics.median(
                        max(s[1] for s in x["self_pss_samples_ns_KiB"]) for x in samples
                    ),
                }
            return {
                "baseline": summary(a),
                "candidate": summary(b),
                "paired_baseline_over_candidate": ab,
                "paired_baseline_over_candidate_MAD": statistics.median(
                    abs(x / y - ab) for x, y in zip(a, b, strict=True)
                ),
                "consumer": seen["consumer"],
                "pairs": 7,
                "memory": memory,
                "regression_signal_over_5pct": ba > 1.05,
            }

        for profile, seed in TIMED:
            first = study(profile, seed, 1)
            # Repeat identical flagged condition only once, never until green.
            retry = study(profile, seed, 2) if first["regression_signal_over_5pct"] else None
            reports[f"{profile}/{seed}"] = {
                "first": first,
                "repeat": retry,
                "review_signal": "reproduced adverse shift: reviewer must assess actual correctness overhead"
                if retry and retry["regression_signal_over_5pct"]
                else "initial flagged shift did not repeat; retain both"
                if retry
                else "bounded control; no threshold trigger, not a speedup",
            }
    put(
        evidence / "nlocal-complete.json",
        {
            "status": "all-scoped-local-contracts-proven",
            "source": {
                "anchor": ref(anchor),
                "baseline": ref(baseline),
                "candidate": ref(candidate),
            },
            "correctness": "anchor exact 1/5, 10/48 visible bytes; candidate 5/5, 48/48; explicit old preserved",
            "ratio_on_defect": None,
            "timing": "fresh-process actual tram run with frozen filename clock and deterministic run ID; independent disk reads excluded; ratios equal-work only",
            "raw_sha256": digest(raw.read_bytes()),
            "reports": reports,
            "limitations": [
                "own-process PSS/RSS only, no fleet/peak bound",
                "no p95 claim from seven pairs",
                "intentional explicit old names retain legacy semantics; see focused tests and connector documentation",
                "no cross-version exactly-once or atomic multi-file claim",
            ],
        },
    )
