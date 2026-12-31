"""Exercise the actual REST read path with a synthetic in-process HTTP transport.

For invalid sizes a two-page observation cap lets the broken baseline demonstrate
the non-progressing/decreasing offset without ever looping indefinitely.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from itertools import islice
from unittest.mock import patch

BASE = "d245811f754d62e2b69b4bd6698c09e2c7ebe1ce"
URL = "https://fixture.invalid/rows"
ERROR = "REST page_size must be >= 1 when pagination is enabled"
INVALID = {"invalid-zero": 0, "invalid-negative": -3}


def invalid_receipt(size):
    return {
        "constructed_clients": 1,
        "requests": [[0, size], [size, size]],
        "pages": [["[]", {"source_url": URL, "page": i}] for i in (0, size)],
        "error": None,
    }


CASES = [
    {
        "id": "c04-rest-offset",
        "profiles": ["ordinary", "large", *INVALID],
        "expected_baseline_failure": {
            profile: {
                "source_shas": [
                    BASE,
                    "c7c02368806411e12682191dad5f35f8eda91f8f",
                    "2ef9d3e1bd619ebc90451f523b0be9e350e44e32",
                ],
                "failure_witness": invalid_receipt(size),
            }
            for profile, size in INVALID.items()
        },
    }
]


def digest(rows):
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def run(case, profile, seed, workdir):
    import httpx

    from tram.connectors.rest.source import RestSource
    from tram.core.exceptions import SourceError

    invalid = profile in INVALID
    size = INVALID.get(profile, 100 if profile == "ordinary" else 256)
    n = 0 if invalid else (131 if profile == "ordinary" else 4103)
    rows = [{"id": i, "v": (i * 13 + seed) % 211} for i in range(n)]
    offsets = list(range(0, n + 1, size)) if not invalid else []
    requests = []
    clients = 0

    def response(request):
        start = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        requests.append([start, limit])
        return httpx.Response(200, json=[] if invalid else rows[start : start + limit])

    original = httpx.Client

    def new_client(**kwargs):
        nonlocal clients
        clients += 1
        return original(transport=httpx.MockTransport(response), **kwargs)

    cfg = {"url": URL, "paginate": True}
    if profile != "ordinary":  # prove runtime default 100, not explicit 100
        cfg["page_size"] = size
    pages, error = [], None
    with patch.object(httpx, "Client", new_client):
        start = time.perf_counter()
        try:
            with closing(RestSource(cfg).read()) as it:
                pages += islice(it, 2 if invalid else len(offsets) + 1)
        except SourceError as exc:
            error = str(exc)
        elapsed = time.perf_counter() - start

    if invalid:
        obs = {
            "constructed_clients": clients,
            "requests": requests,
            "pages": [[p.decode(), meta] for p, meta in pages],
            "error": error,
        }
        want = {"constructed_clients": 0, "requests": [], "pages": [], "error": ERROR}
    else:
        emitted = [row for payload, _ in pages for row in json.loads(payload)]
        obs = {
            "constructed_clients": clients,
            "requests": requests,
            "error": error,
            "metadata": [meta for _, meta in pages],
            "rows": len(emitted),
            "digest": digest(emitted),
        }
        want = {
            "constructed_clients": 1,
            "requests": [[i, size] for i in offsets],
            "error": None,
            "metadata": [{"source_url": URL, "page": i} for i in offsets],
            "rows": n,
            "digest": digest(rows),
        }
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": obs == want,
        "observables": obs,
        "failure_witness": None if obs == want else obs,
        "metrics": {"http_requests": len(requests), "pages_yielded": len(pages)},
    }
