"""Asset synchronisation — pull schemas and MIBs from manager before running a pipeline.

Called by the worker agent before each pipeline execution.  When TRAM_MODE=worker
the worker pod has no persistent storage for user-uploaded assets; this module
fetches them on-demand from the manager's REST API and writes them to the
emptyDir volume at /data (or TRAM_DATA_DIR).

Strategy
--------
Schemas
    Fetch ALL schema files listed by GET /api/schemas on every run.
    Fetching the full set handles multi-file Protobuf bundles where
    one .proto imports another from the same directory — we can't know
    which files are transitively required without parsing every import
    graph, so pulling everything is simpler and always correct.
    Schema files are small text files; the round-trip is negligible.

MIBs
    Fetch only the modules explicitly named in the pipeline config
    (mib_modules: [...]). Standard MIBs (IF-MIB, ENTITY-MIB, …) are
    baked into the worker image at /mibs and never need to be fetched.
    Custom/vendor MIBs uploaded via the UI live on the manager's PVC
    and are pulled here into the emptyDir /data/mibs directory.

    v1.5.0 dual-format sync (GH #72): each referenced MIB is fetched in
    BOTH compiled formats — the pysmi ``.py`` module and the tsmi JSON IR
    bundle — via GET /api/mibs/{name}?format=py and ?format=json. There is
    no per-worker format negotiation; every worker pulls both and its own
    SNMP stack loads whichever file it understands (legacy loads the ``.py``,
    trishul loads the ``.json``). Missing formats 404 and are skipped — a
    manager that only has one format for a MIB still syncs cleanly.

Auth
    If TRAM_API_KEY is set on the worker, it is forwarded as
    X-API-Key on every request to the manager.

Errors
    All errors are logged at WARNING level and swallowed.  A missing
    asset will surface as a clear error when the executor actually
    tries to open the file, which is the right place to fail.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

_SCHEMA_SUBDIR = "schemas"
_MIB_SUBDIR    = "mibs"


def _content_matches(path: Path, content: bytes) -> bool:
    """True if *path* already holds exactly *content*.

    Skipping the write when bytes are identical stops mtime churn on every
    worker run, which otherwise grows mtime-keyed serializer caches unboundedly.
    """
    try:
        return path.is_file() and path.read_bytes() == content
    except OSError:
        return False


# ── Public API ─────────────────────────────────────────────────────────────


def collect_mib_modules(config) -> list[str]:
    """Return deduplicated MIB module names referenced by *config*.

    Walks source and all sinks looking for ``mib_modules`` fields.
    """
    names: list[str] = []

    src = getattr(config, "source", None)
    if src is not None:
        names.extend(getattr(src, "mib_modules", None) or [])

    for sink in getattr(config, "sinks", None) or []:
        names.extend(getattr(sink, "mib_modules", None) or [])

    return list(dict.fromkeys(names))   # deduplicate, preserve order


def sync_assets(
    config,
    manager_url: str,
    data_dir: str = "/data",
    api_key: str = "",
) -> None:
    """Fetch all manager schemas + pipeline-referenced MIBs into *data_dir*.

    No-op when *manager_url* is empty (standalone / local mode).
    """
    if not manager_url:
        return

    mib_modules = collect_mib_modules(config)

    headers: dict[str, str] = {}
    if api_key:
        headers["X-API-Key"] = api_key

    schema_dir = Path(data_dir) / _SCHEMA_SUBDIR
    mib_dir    = Path(data_dir) / _MIB_SUBDIR

    try:
        with httpx.Client(
            base_url=manager_url,
            headers=headers,
            timeout=30,
            follow_redirects=True,
        ) as client:
            _sync_all_schemas(client, schema_dir)
            for mib_name in mib_modules:
                _sync_mib(client, mib_name, mib_dir)
    except Exception as exc:
        logger.warning(
            "Asset sync failed",
            extra={"manager_url": manager_url, "error": str(exc)},
        )


# ── Internals ──────────────────────────────────────────────────────────────


def _safe_join(base_dir: Path, rel_path: str) -> Path | None:
    """Join *rel_path* under *base_dir*, rejecting traversal or absolute escapes."""
    if not rel_path or rel_path.startswith(("/", "\\")) or "\\" in rel_path or "\x00" in rel_path:
        return None
    parts = Path(rel_path).parts
    if any(part in ("..", "") for part in parts):
        return None
    root = base_dir.resolve()
    dest = (base_dir / rel_path).resolve()
    try:
        dest.relative_to(root)
    except ValueError:
        return None
    if dest == root:
        return None
    return dest


def _atomic_write_bytes(dest: Path, content: bytes) -> None:
    """Atomically write *content* to *dest* via a sibling temp file + os.replace."""
    import tempfile

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _sync_all_schemas(client: httpx.Client, schema_dir: Path) -> None:
    """Fetch every schema file listed by GET /api/schemas."""
    try:
        resp = client.get("/api/schemas")
        resp.raise_for_status()
        entries = resp.json()
    except Exception as exc:
        logger.warning("Could not list schemas from manager: %s", exc)
        return

    if not entries:
        return

    for entry in entries:
        rel_path = entry.get("path", "")
        if not rel_path:
            continue
        dest = _safe_join(schema_dir, rel_path)
        if dest is None:
            logger.warning("Rejected unsafe schema path from manager: %r", rel_path)
            continue
        try:
            r = client.get(f"/api/schemas/{rel_path}")
            r.raise_for_status()
            if _content_matches(dest, r.content):
                logger.debug("Schema %s unchanged, skipping write", rel_path)
                continue
            _atomic_write_bytes(dest, r.content)
            logger.debug("Synced schema %s", rel_path)
        except Exception as exc:
            logger.warning("Failed to fetch schema %s: %s", rel_path, exc)


def _sync_mib(client: httpx.Client, mib_name: str, mib_dir: Path) -> None:
    """Fetch a compiled MIB in both formats from GET /api/mibs/{mib_name}.

    v1.5.0 (GH #72): requests ``?format=py`` and ``?format=json`` so the
    worker's emptyDir holds whatever its SNMP stack needs regardless of the
    manager's compile backend. A 404 for a format means the manager has no
    artifact of that kind (standard MIBs baked into the image return 404 for
    both) — that is fine and skipped.

    The ``json`` body is validated before writing (C7): a pre-v1.5.0 manager
    serves ``.py`` content with HTTP 200 even for ``?format=json`` — a
    mixed-stack rolling upgrade would otherwise write a ``.py`` module under
    a ``.json`` name and the trishul stack would choke on it later. Content
    that is not a tsmi JSON IR bundle is logged and skipped.
    """
    from tram.core.mib_compiler import is_mib_bundle_content, validate_mib_name

    try:
        validate_mib_name(mib_name)
    except ValueError:
        logger.warning("Rejected unsafe MIB name during asset sync: %r", mib_name)
        return

    mib_dir.mkdir(parents=True, exist_ok=True)
    for fmt in ("py", "json"):
        dest = _safe_join(mib_dir, f"{mib_name}.{fmt}")
        if dest is None:
            logger.warning("Rejected unsafe MIB destination path: %r", mib_name)
            continue
        try:
            resp = client.get(f"/api/mibs/{mib_name}", params={"format": fmt})
            if resp.status_code == 404:
                # Standard MIBs baked into image — not present on manager, that's fine
                logger.debug("MIB %s.%s not on manager (likely baked into image)", mib_name, fmt)
                continue
            resp.raise_for_status()
            if fmt == "json" and not is_mib_bundle_content(resp.content):
                logger.warning(
                    "MIB %s.json from manager is not a tsmi JSON bundle — "
                    "skipping (mixed-stack upgrade guard; an older manager "
                    "may have served the .py artifact for ?format=json)",
                    mib_name,
                )
                continue
            if _content_matches(dest, resp.content):
                logger.debug("MIB %s.%s unchanged, skipping write", mib_name, fmt)
                continue
            _atomic_write_bytes(dest, resp.content)
            logger.debug("Synced MIB %s.%s", mib_name, fmt)
        except Exception as exc:
            logger.warning("Failed to fetch MIB %s (%s): %s", mib_name, fmt, exc)
