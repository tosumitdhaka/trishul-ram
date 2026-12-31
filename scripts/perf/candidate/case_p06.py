"""Measure actual disk-backed HTTP file check/mark, with independent durable oracle."""

from __future__ import annotations

import hashlib
import json
import random
import time
from datetime import datetime
from pathlib import Path

CASES = [{"id": "p06", "profiles": ["single", "ten", "large"], "expected_baseline_failure": False}]


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def run(case: str, profile: str, seed: int, workdir: Path) -> dict:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import event, text

    from tram.api.routers.internal import router
    from tram.persistence.db import TramDB

    n, repeats = {"single": (1, 16), "ten": (10, 8), "large": (500, 2)}[profile]
    rng = random.Random(seed)
    app = FastAPI()
    app.include_router(router)
    db = app.state.db = TramDB(url=f"sqlite:///{workdir}/p06.db")
    elapsed = {"check": 0.0, "mark": 0.0}
    counts = {"selects": 0, "inserts": 0, "commits": 0}
    status = []
    expected_status = []
    actual_check, want_check = [], []
    actual_mark, expected_mark = [], []
    expected_keys = set()
    existing = set()
    prefix = "/api/internal/processed-files/"
    active = False

    def cursor(_conn, _cursor, sql, _params, _ctx, _many):
        if active and "PROCESSED_FILES" in sql.upper():
            s = sql.lstrip().upper()
            counts["selects"] += int(s.startswith("SELECT"))
            counts["inserts"] += int(s.startswith("INSERT"))

    def commit(_conn):
        counts["commits"] += int(active)

    event.listen(db._engine, "before_cursor_execute", cursor)
    event.listen(db._engine, "commit", commit)
    try:
        with TestClient(app) as client:
            # Untimed unique namespace warms application event loop, DB pool
            # and typical route handling; later work always uses fresh keys.
            warm = {"pipeline_name": "warm", "files": [{"source_key": "s", "filepath": "warm"}]}
            for action in ("mark", "check"):
                resp = client.post(prefix + action, json=warm)
                resp.raise_for_status()
            for r in range(repeats):
                pipeline, source = f"p{r}", "s"
                names = [f"/p06/{rng.randrange(10**6)}-{i}.csv" for i in range(n)]
                rng.shuffle(names)
                body = {
                    "pipeline_name": pipeline,
                    "files": [{"source_key": source, "filepath": name} for name in names],
                }
                # Alternate all-new/check-mixed on single, otherwise half of keys exist.
                seen = names[r % 2::2]
                if seen:
                    with db._engine.begin() as conn:
                        conn.execute(text(
                            "INSERT INTO processed_files "
                            "(pipeline_name,source_key,filepath,processed_at) "
                            "VALUES (:p,:s,:f,:ts)"
                        ), [{"p": pipeline, "s": source, "f": f, "ts": "preserve-original"} for f in seen])
                existing.update((pipeline, source, name) for name in seen)
                expected_keys.update((pipeline, source, name) for name in names)
                for action in ("check", "mark"):
                    active = True
                    try:
                        begin = time.perf_counter()
                        resp = client.post(prefix + action, json=body)
                        elapsed[action] += time.perf_counter() - begin
                    finally:
                        active = False
                    status.append(resp.status_code)
                    expected_status.append(200)
                    if action == "check":
                        actual_check.append(resp.json())
                        want_check.append({"processed": [(pipeline, source, name) in existing for name in names]})
                    else:
                        actual_mark.append(resp.json())
                        expected_mark.append({"ok": True})
        with db._engine.connect() as conn:
            product = {tuple(row[:3]): row[3] for row in conn.execute(text(
                "SELECT pipeline_name,source_key,filepath,processed_at FROM processed_files "
                "WHERE pipeline_name != 'warm'"
            ))}
        # Validate the consumer using an independent disk read. Timestamps are
        # nondeterministic for *new* rows, preexisting timestamps must be untouched.
        times_ok = True
        try:
            for key, ts in product.items():
                if key in existing:
                    times_ok &= ts == "preserve-original"
                else:
                    times_ok &= datetime.fromisoformat(ts).tzinfo is not None
        except (ValueError, TypeError):
            times_ok = False
        checks = {
            "http_status": status == expected_status,
            "checks": actual_check == want_check,
            "marks": actual_mark == expected_mark,
            "durable": set(product) == expected_keys,
            "timestamps": times_ok,
        }
        failed = [k for k, v in checks.items() if not v]
        return {
            "elapsed_seconds": sum(elapsed.values()),
            "oracle_ok": not failed,
            "failure_witness": {"failed": failed} if failed else None,
            "observables": {
                "http_status": status,
                "check_digest": _hash(actual_check),
                "mark_digest": _hash(actual_mark),
                "key_count": len(product),
                "durable_key_digest": _hash(sorted(product)),
                "timestamps_preserved_or_valid_new": times_ok,
            },
            "metrics": {**counts, "request_pairs": repeats, "files_per_request": n,
                        "check_seconds": elapsed["check"], "mark_seconds": elapsed["mark"]},
        }
    finally:
        event.remove(db._engine, "before_cursor_execute", cursor)
        event.remove(db._engine, "commit", commit)
        db.close()
