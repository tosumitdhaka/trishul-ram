"""Ordinary ES source lifecycle with a finite offline SDK node; no socket/service."""
from __future__ import annotations

import hashlib
import importlib.metadata
import inspect
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def row(i):
    return {"id": i, "value": f"fixture-{i}-λ", "rating": None if i % 2 else i * 2}


class Fixture:
    def __init__(self, folder, sdk):
        self.sdk = sdk
        self.db = sqlite3.connect(folder / "wire.sqlite")
        self.db.executescript(
            "CREATE TABLE events(seq INTEGER PRIMARY KEY,node INTEGER,op TEXT,detail TEXT);"
            "CREATE TABLE nodes(id INTEGER PRIMARY KEY,closed INTEGER NOT NULL);"
            "CREATE TABLE contexts(node INTEGER PRIMARY KEY,token TEXT,stage INTEGER,released INTEGER);"
        )
        self.c = self.db.cursor()

    def event(self, node, op, detail):
        self.c.execute("INSERT INTO events(node,op,detail) VALUES (?,?,?)", (node, op, encode(detail)))
        self.db.commit()

    def snapshot(self):
        return {
            "unclosed_nodes": self.c.execute("SELECT count(*) FROM nodes WHERE closed=0").fetchone()[0],
            "unreleased_contexts": self.c.execute("SELECT count(*) FROM contexts WHERE released=0").fetchone()[0],
        }

    def build(self, *args, **kw):
        from elastic_transport import ApiResponseMeta, BaseNode, HttpHeaders
        from elastic_transport._node._base import NodeApiResponse

        fixture = self
        assert not args and kw == {"hosts": ["http://127.0.0.1:1"], "verify_certs": True}
        class Node(BaseNode):
            def __init__(self, config):
                super().__init__(config)
                assert config.host == "127.0.0.1" and config.port == 1
                self.n = fixture.c.execute("INSERT INTO nodes(closed) VALUES (0)").lastrowid
                fixture.event(self.n, "node-open", {})

            def close(self):
                fixture.event(self.n, "node-close-attempt", {})
                assert fixture.c.execute("SELECT closed FROM nodes WHERE id=?", (self.n,)).fetchone() == (0,)
                fixture.c.execute("UPDATE nodes SET closed=1 WHERE id=?", (self.n,))
                fixture.event(self.n, "node-closed", {})

            def perform_request(self, method, target, body=None, headers=None, request_timeout=None):
                uri = urlsplit(target)
                query = dict(parse_qsl(uri.query))
                document = json.loads(body or b"{}")
                n = self.n
                assert fixture.c.execute("SELECT closed FROM nodes WHERE id=?", (n,)).fetchone() == (0,)

                def response(payload):
                    return NodeApiResponse(
                        ApiResponseMeta(
                            200, "1.1",
                            HttpHeaders({"content-type": "application/json", "x-elastic-product": "Elasticsearch"}),
                            0.0, self.config,
                        ),
                        json.dumps(payload).encode(),
                    )

                if method == "POST" and uri.path == "/fixture/_search":
                    assert query == {"scroll": "2m"} and document == {"query": {"match_all": {}}, "size": 2}
                    fixture.event(n, "search", {"query": query, "body": document})
                    stage, token = 1, f"fixture-{n}-1"
                    fixture.c.execute("INSERT INTO contexts VALUES(?,?,?,0)", (n, token, stage))
                elif method == "POST" and uri.path == "/_search/scroll":
                    token, stage, released = fixture.c.execute(
                        "SELECT token,stage,released FROM contexts WHERE node=?", (n,),
                    ).fetchone()
                    assert not query and document == {"scroll": "2m", "scroll_id": token} and released == 0
                    fixture.event(n, "scroll", {"query": query, "body": document})
                    stage += 1
                    assert stage <= 4
                    token = f"fixture-{n}-{stage}"
                    fixture.c.execute("UPDATE contexts SET token=?,stage=? WHERE node=?", (token, stage, n))
                elif method == "DELETE" and uri.path == "/_search/scroll":
                    token, stage, released = fixture.c.execute(
                        "SELECT token,stage,released FROM contexts WHERE node=?", (n,),
                    ).fetchone()
                    # The finite fixture only handles its own exact individual token.
                    assert not query and document == {"scroll_id": token} and released == 0
                    timeout = request_timeout if isinstance(request_timeout, (float, int)) else "default"
                    fixture.event(n, "clear", {"query": query, "body": document, "timeout": timeout})
                    fixture.c.execute("UPDATE contexts SET released=1 WHERE node=?", (n,))
                    payload = {"succeeded": True, "num_freed": 1}
                    fixture.event(n, "clear-receipt", payload)
                    return response(payload)
                else:
                    raise AssertionError("unexpected ordinary fixture request")
                ids = {1: [1, 2], 2: [3, 4], 3: [5], 4: []}[stage]
                payload = {
                    "_scroll_id": token,
                    "hits": {"hits": [{"_source": row(i), "_id": str(i), "_index": "fixture"} for i in ids]},
                }
                fixture.event(n, "page", {"stage": stage, "body": payload})
                return response(payload)

        return self.sdk(**kw, node_class=Node)


def network_disabled(*a, **kw):
    raise AssertionError("The local offline SDK fixture does not permit socket connections")


def run(src, profile, folder):
    import elasticsearch
    from typer.testing import CliRunner

    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.cli.main import app
    from tram.connectors.elasticsearch.source import ElasticsearchSource
    from tram.connectors.local.sink import LocalSink
    from tram.pipeline.executor import PipelineExecutor
    from tram.registry import registry

    assert Path(inspect.getfile(ElasticsearchSource)).resolve() == src / "tram/connectors/elasticsearch/source.py"
    assert Path(inspect.getfile(LocalSink)).resolve() == src / "tram/connectors/local/sink.py"
    assert Path(inspect.getfile(PipelineExecutor)).resolve() == src / "tram/pipeline/executor.py"
    assert registry._sources["elasticsearch"] is ElasticsearchSource

    imported = {}
    for obj in (ElasticsearchSource, LocalSink, PipelineExecutor):
        path = Path(inspect.getfile(obj)).resolve()
        imported[path.relative_to(src).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    def git_ref(name):
        return subprocess.check_output(["git", "-C", str(src), "rev-parse", name], text=True).strip()
    source_identity = {"commit": git_ref("HEAD"), "tree": git_ref("HEAD^{tree}"), "imported": imported}
    fixture = Fixture(folder, elasticsearch.Elasticsearch)
    result = {
        "profile": profile, "pid": os.getpid(), "sdk": importlib.metadata.version("elasticsearch"),
        "transport": importlib.metadata.version("elastic-transport"), "source": source_identity, "observations": [],
    }
    observations = result["observations"]

    with patch.object(elasticsearch, "Elasticsearch", fixture.build), patch.object(socket.socket, "connect", network_disabled), patch.object(socket.socket, "connect_ex", network_disabled):
        if profile == "cancel16":
            source = ElasticsearchSource({"hosts": ["http://127.0.0.1:1"], "index": "fixture", "batch_size": 2})
            for _ in range(16):
                iterator = source.read()
                data = []
                for _ in range(2):
                    payload, meta = next(iterator)
                    data.append({"bytes_hex": payload.hex(), "meta": meta})
                iterator.close()
                iterator.close()
                source.close()
                observations.append({"pages": data, "resources": fixture.snapshot()})
        else:
            config = {
                "name": "es-lifecycle-fixture", "on_error": "abort",
                "source": {"type": "elasticsearch", "hosts": ["http://127.0.0.1:1"], "index": "fixture", "batch_size": 2},
                "serializer_in": {"type": "json"}, "serializer_out": {"type": "json", "ensure_ascii": False},
                "transforms": [],
                "sinks": [{"type": "local", "path": "consumer", "file_mode": "single",
                           "filename_template": "part-{part}.json", "retry_count": 0}],
            }
            if profile == "early4":
                config["batch_size"] = 4
            assert profile in ("normal", "early4")
            pipeline = folder / "pipeline.yaml"
            pipeline.write_text(encode(config) + "\n", encoding="utf-8")
            # The installed console expects YAML but accepts JSON as its YAML subset.
            batch_run = PipelineExecutor.batch_run
            commit = LocalSink.commit
            ack = ElasticsearchSource.ack

            def capture_batch(obj, *args, **kwargs):
                ret = batch_run(obj, *args, **kwargs)
                result["batch"] = {k: getattr(getattr(ret, k), "value", getattr(ret, k)) for k in
                                   ("status", "records_in", "records_out", "records_skipped", "error")}
                return ret

            def capture_commit(obj, **kw):
                ret = commit(obj, **kw)
                observations.append({"commit": {"confirmed": ret.confirmed, "tier": str(ret.tier)}})
                return ret

            def capture_ack(obj, meta, disposition):
                observations.append({"ack": str(disposition)})
                return ack(obj, meta, disposition)

            with patch.object(PipelineExecutor, "batch_run", capture_batch), patch.object(LocalSink, "commit", capture_commit), patch.object(ElasticsearchSource, "ack", capture_ack):
                out = CliRunner().invoke(app, ["run", str(pipeline)], env={"NO_COLOR": "1", "COLUMNS": "220"}, color=False)
                (folder / "cli.txt").write_text(out.output, encoding="utf-8")
                result["exit"] = out.exit_code
                assert out.exit_code == 0 and out.exception is None
            observations.append({"resources": fixture.snapshot()})
    fixture.db.close()
    return result


if __name__ == "__main__":
    logging.raiseExceptions = False
    src, profile, folder = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]).resolve()
    assert folder.is_dir() and not list(folder.iterdir())
    print(encode(run(src, profile, folder)))
