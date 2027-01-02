"""Release-only kind smoke: register two real pipelines, dispatch and verify worker output."""

import hashlib
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path
from uuid import UUID

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

WORKER = "trishul-ram-worker-0"
BASE = "http://127.0.0.1:30001/api/"


def expected_version(env):
    pr = env.get("CANDIDATE_PR")
    if pr is None and "CANDIDATE_VERSION" not in env:
        # Historical release-only invocation before explicit PR version wiring.
        return "1.14.2"
    expected = {"146": "1.14.2", "161": "1.14.3"}.get(pr)
    if (
        expected is None
        or env.get("CANDIDATE_VERSION") != expected
        or env.get("GITHUB_EVENT_NAME") != "pull_request"
        or env.get("GITHUB_REPOSITORY") != "tosumitdhaka/trishul-ram"
        or env.get("GITHUB_REF") != f"refs/pull/{pr}/merge"
    ):
        raise ValueError("unexpected deployed candidate PR/version context")
    return expected


def variants():
    # Equal-length records keep every survivor past the first byte-range shard.
    values = ["payload-" + str(i).zfill(3) + "x" * 80 for i in range(120)]
    data = b"".join((json.dumps({"i": i, "v": v}) + "\n").encode() for i, v in enumerate(values))
    wanted = ("id,payload\r\n" + "".join(f"{i},{values[i]}\r\n" for i in range(90, 120))).encode()
    yield "header", "ndjson", "csv", data, wanted, 120, 30, {
        "process_workers": 2,
        "transforms": [
            {"type": "filter", "condition": "i >= 90"},
            {"type": "project", "fields": {"id": "i", "payload": "v"}},
        ],
    }
    rows = [{"id": i, "a": [None, 1, None, 2][i % 4], "b": [None, 1, 3, 4][i % 4]} for i in range(1024)]
    table = pa.Table.from_pylist(rows)
    out = io.BytesIO()
    pq.write_table(table, out, row_group_size=512)
    expected = pa.Table.from_pylist([r for r in rows if r["a"] == r["b"]], schema=table.schema)
    yield "nullable", "parquet", "parquet", out.getvalue(), expected, 1024, 512, {
        "transforms": [{"type": "filter", "condition": "a == b"}],
    }


def kube(*args, data=None):
    return subprocess.run(
        ["kubectl", *args], input=data, stdout=subprocess.PIPE, check=True, timeout=30,
    ).stdout


def run():
    version = expected_version(os.environ)
    cluster = os.environ["CLUSTER_NAME"]
    assert re.fullmatch(r"ram-smoke-\d+-\d+", cluster)
    assert os.environ["NAMESPACE"] == "ram-smoke"
    assert os.environ["KUBECONFIG"] == str(Path(os.environ["RUNNER_TEMP"]) / "ram-smoke.kubeconfig")
    assert kube("config", "current-context").decode().strip() == f"kind-{cluster}"
    assert re.fullmatch(r"[0-9a-f]{40}", os.environ["CANDIDATE_SHA"])
    pod = ["-n", "ram-smoke", "exec", "-i", WORKER, "--"]
    assert kube(*pod, "id", "-u").strip() == b"1000"
    receipts = []
    with httpx.Client(base_url=BASE, trust_env=False, follow_redirects=False, timeout=10) as api:
        assert api.get("meta").raise_for_status().json()["version"] == version
        ready = api.get("ready").raise_for_status().json()
        assert (ready["status"], ready["db_engine"], ready["cluster"]) == ("ready", "sqlite", "manager · 3/3 workers")
        for name, fmt, out_fmt, raw, expected, n_in, n_out, flags in variants():
            root = f"/tmp/{cluster}-{name}"
            pipeline = f"ram-release-{name}"
            output = f"result.{out_fmt}"
            src = f"input.{fmt}"
            # Refuse stale or preexisting fixtures; ephemeral worker /tmp is writable under UID 1000.
            kube(*pod, "mkdir", root)
            kube(*pod, "mkdir", root + "/in", root + "/out")
            kube(*pod, "python", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
                 f"{root}/in/{src}", data=raw)
            config = {
                "name": pipeline, "enabled": True, "schedule": {"type": "manual"},
                "workers": {"list": [WORKER]}, "on_error": "abort",
                "source": {"type": "local", "path": root + "/in", "file_pattern": src, "skip_processed": False},
                "serializer_in": {"type": fmt}, "serializer_out": {"type": out_fmt},
                "sinks": [{"type": "local", "path": root + "/out", "filename_template": output}], **flags,
            }
            response = api.post("pipelines", content=json.dumps(config), headers={"Content-Type": "text/plain"})
            assert response.status_code == 201, (pipeline, response.status_code, response.text[:500])
            response = api.post(f"pipelines/{pipeline}/run")
            assert response.status_code == 202, (pipeline, response.status_code)
            run_id = str(UUID(response.json()["run_id"]))
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                poll = api.get(f"runs/{run_id}")
                if poll.status_code != 404:
                    result = poll.raise_for_status().json()
                    if result.get("status") in ("success", "partial", "aborted", "failed"):
                        break
                time.sleep(0.5)
            else:
                raise RuntimeError(f"no terminal outcome for {pipeline} ({run_id})")
            assert (result["status"], result["pipeline"], result["node"]) == ("success", pipeline, WORKER), result
            assert [result[k] for k in ("records_in", "records_out", "records_skipped", "dlq_count")] == [n_in, n_out, 0, 0], result
            assert not result["error"] and not result["errors"], result
            assert kube(*pod, "ls", "-A", root + "/out").decode().splitlines() == [output]
            delivered = kube(*pod, "cat", f"{root}/out/{output}")
            if out_fmt == "csv":
                assert delivered == expected, "exact CSV header, values or ordering differ"
            else:
                assert pq.read_table(io.BytesIO(delivered)).equals(expected), "typed/null rows or order differ"
            receipts.append({"case": name, "run_id": run_id, "worker": WORKER, "status": result["status"],
                             "records_in": n_in, "records_out": n_out, "output_sha256": hashlib.sha256(delivered).hexdigest()})
    evidence = {"version": version, "head": os.environ["CANDIDATE_SHA"], "base": os.environ["BASE_SHA"],
                "synthetic": os.environ["GITHUB_SHA"], "tree": os.environ["CANDIDATE_TREE"], "pipelines": receipts}
    Path(os.environ["RUNNER_TEMP"], "ram-smoke-screens", "pipeline-receipts.json").write_text(json.dumps(evidence, indent=2))
    print(json.dumps(evidence))


if __name__ == "__main__":
    run()
