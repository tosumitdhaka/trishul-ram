"""MIB management API — list, upload, download, and delete compiled MIB modules."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from pydantic import BaseModel

from tram.api.routers._errors import internal_error_detail
from tram.core.config import snmp_stack
from tram.core.mib_compiler import (
    SUPPORTED_MIB_SOURCE_FILE_HINT,
    MibCompileFailure,
    MibSupportUnavailable,
    available_compiled_mibs,
    available_source_mibs,
    bundled_mib_source_dirs,
    compile_mibs,
    compile_mibs_async,
    delete_mib_artifacts,
    is_mib_bundle_json,
    is_supported_mib_source_filename,
    list_mib_source_files,
    mib_candidates,
    mib_source_dir,
    mib_source_module_name,
    persist_mib_source,
    validate_mib_name,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mibs", tags=["mibs"])

_IMPORTS_BLOCK_RE = re.compile(r"\bIMPORTS\b(?P<body>.*?);", re.IGNORECASE | re.DOTALL)
_FROM_MIB_RE = re.compile(r"\bFROM\s+([A-Za-z0-9][A-Za-z0-9_-]*)\b")
_LINE_COMMENT_RE = re.compile(r"--.*?$", re.MULTILINE)


def _mib_dir() -> str:
    return os.environ.get("TRAM_MIB_DIR", "/mibs")


def _extract_imported_mibs(text: str) -> list[str]:
    text = _LINE_COMMENT_RE.sub("", text)
    found: list[str] = []
    for match in _IMPORTS_BLOCK_RE.finditer(text):
        for mib_name in _FROM_MIB_RE.findall(match.group("body")):
            if mib_name not in found:
                found.append(mib_name)
    return found


def _classify_imports(
    mib_name: str,
    imported: list[str],
    builtin_names: set[str],
    local_available_before: set[str],
    compiled_before: set[str],
    available_after: set[str],
    compiled_after: set[str],
    results: dict,
) -> dict:
    builtin_imports = sorted(name for name in imported if name in builtin_names)
    local_imports = sorted(
        name for name in imported if name not in builtin_names and name in local_available_before
    )
    unresolved_imports = sorted(
        name
        for name in imported
        if name not in builtin_names and name not in available_after
    )
    resolved_imports = sorted(
        name
        for name in imported
        if name not in builtin_names
        and name not in local_available_before
        and name not in unresolved_imports
    )

    if mib_name in compiled_after or results.get(mib_name) == "compiled":
        target_status = "compiled"
    elif mib_name in builtin_names:
        target_status = "builtin_available"
    elif mib_name in compiled_before:
        target_status = "already_available"
    elif unresolved_imports:
        target_status = "unresolved_dependencies"
    elif results.get(mib_name) == "failed":
        target_status = "compile_failed"
    else:
        target_status = "no_change"

    return {
        "imports": imported,
        "builtin_imports": builtin_imports,
        "local_imports": local_imports,
        "resolved_imports": resolved_imports,
        "unresolved_imports": unresolved_imports,
        "target_status": target_status,
    }


def _mib_key(name: str) -> str:
    return min(mib_candidates(name))


def _scan_compiled_entries(mib_dir: str) -> dict[str, dict]:
    """Scan ``TRAM_MIB_DIR`` for compiled artifacts in both formats.

    v1.5.0 dual-format corpus: pysmi ``.py`` modules and tsmi JSON IR bundles
    (``<MODULE>.json``) coexist in the same directory. The tsmi ``manifest.json``
    / ``oid_index.json`` sidecars are not modules and are skipped. The
    backward-compat ``file``/``size_bytes`` fields prefer the ``.py`` artifact
    when both exist; ``formats`` lists every available format.
    """
    entries: dict[str, dict] = {}
    if not os.path.isdir(mib_dir):
        return entries

    for fname in sorted(os.listdir(mib_dir)):
        if fname.startswith("_"):
            continue
        path = os.path.join(mib_dir, fname)
        if fname.endswith(".py"):
            stem, fmt = fname[:-3], "py"
        elif fname.endswith(".json") and is_mib_bundle_json(path):
            stem, fmt = fname[:-5], "json"
        else:
            continue

        key = _mib_key(stem)
        entry = entries.setdefault(
            key,
            {"name": stem, "formats": [], "file": None, "size_bytes": 0},
        )
        entry["formats"].append(fmt)
        if fmt == "py" or entry["file"] is None:
            entry["file"] = fname
            entry["size_bytes"] = os.path.getsize(path)
    return entries


def _scan_source_entries(*, include_bundled: bool, mib_dir: str) -> dict[str, dict]:
    source_dir = mib_source_dir(mib_dir)
    source_roots: list[tuple[str, str]] = [("local", source_dir)]
    if include_bundled:
        source_roots.extend(("bundled", path) for path in bundled_mib_source_dirs())

    entries: dict[str, dict] = {}
    for origin, root in source_roots:
        if not os.path.isdir(root):
            continue
        for path in list_mib_source_files(root, recursive=True):
            mib_name = mib_source_module_name(path.name)
            if mib_name is None:
                continue
            key = _mib_key(mib_name)
            current = entries.get(key)
            if current and current["origin"] == "local":
                continue
            entries[key] = {
                "name": mib_name,
                "file": str(path.relative_to(root)),
                "size_bytes": path.stat().st_size,
                "origin": origin,
                "path": path,
            }
    return entries


# ── GET /api/mibs ────────────────────────────────────────────────────────────


@router.get("")
def list_mibs() -> list[dict]:
    """List locally managed MIB modules with raw/compiled artifact visibility.

    The page intentionally focuses on the local managed set:
    - raw ASN.1 sources in the local source store
    - compiled Python modules in TRAM_MIB_DIR

    Bundled readonly base MIBs are not listed on their own to avoid flooding
    the UI, but their raw source is surfaced as a fallback when a listed local
    module also exists in the bundled source tree.
    """
    mib_dir = _mib_dir()
    compiled_entries = _scan_compiled_entries(mib_dir)
    local_source_entries = _scan_source_entries(include_bundled=False, mib_dir=mib_dir)
    source_entries_with_fallback = _scan_source_entries(include_bundled=True, mib_dir=mib_dir)

    keys = sorted(set(compiled_entries) | set(local_source_entries))
    rows: list[dict] = []
    for key in keys:
        compiled = compiled_entries.get(key)
        raw = source_entries_with_fallback.get(key)
        display_name = (
            (local_source_entries.get(key) or raw or compiled or {}).get("name")
            or key
        )
        rows.append({
            "name": display_name,
            "raw_available": raw is not None,
            "raw_file": raw["file"] if raw else None,
            "raw_size_bytes": raw["size_bytes"] if raw else None,
            "raw_origin": raw["origin"] if raw else None,
            "compiled_available": compiled is not None,
            "compiled_file": compiled["file"] if compiled else None,
            "compiled_size_bytes": compiled["size_bytes"] if compiled else None,
            "compiled_formats": compiled["formats"] if compiled else None,
        })
    return rows


# ── POST /api/mibs/upload ────────────────────────────────────────────────────


@router.post("/upload")
async def upload_mib(
    file: UploadFile = File(...),
    resolve_missing: bool = Query(
        False,
        description="When true, also try mibs.pysnmp.com for missing imported MIBs.",
    ),
    permissive: bool = Query(
        False,
        description="When true, enable permissive SMIv2 parsing for non-strict vendor MIBs.",
    ),
) -> dict:
    """Upload a raw ASN.1 MIB source file and compile it to TRAM_MIB_DIR.

    Supported source filenames match pysmi's reader behavior: extensionless,
    ``.mib``, ``.my``, or ``.txt`` (case-insensitive). Uploads compile against
    the persisted local ASN.1 source store plus compiled artifacts in
    ``TRAM_MIB_DIR``. When ``resolve_missing=true``, missing imports are also
    fetched from ``mibs.pysnmp.com`` and cached locally.

    Requires the compile backend for the active ``TRAM_SNMP_STACK``:
    ``tram[mib]`` (pysmi) for ``legacy``, ``tram[snmp]`` (trishul-smi) for
    ``trishul``. The trishul backend writes the tsmi JSON IR bundle
    (``<MODULE>.json``) into ``TRAM_MIB_DIR`` instead of a ``.py`` module.
    """
    filename = file.filename or ""
    if not is_supported_mib_source_filename(filename):
        raise HTTPException(
            status_code=400,
            detail=(
                "Uploaded file must be a supported ASN.1 MIB source filename "
                f"({SUPPORTED_MIB_SOURCE_FILE_HINT})"
            ),
        )

    mib_dir = _mib_dir()
    source_dir = mib_source_dir(mib_dir)
    bundled_source_dirs = bundled_mib_source_dirs()
    os.makedirs(mib_dir, exist_ok=True)

    max_upload_bytes = int(os.environ.get("TRAM_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
    content = await file.read(max_upload_bytes + 1)
    if len(content) > max_upload_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"MIB upload exceeds maximum allowed size ({max_upload_bytes} bytes)",
        )
    mib_name = mib_source_module_name(filename)
    assert mib_name is not None
    imported_mibs = _extract_imported_mibs(content.decode("utf-8", errors="ignore"))
    compiled_before = available_compiled_mibs(mib_dir)
    local_available_before = compiled_before | available_source_mibs(source_dir)
    for bundled_dir in bundled_source_dirs:
        local_available_before |= available_source_mibs(bundled_dir)
    persist_mib_source(source_dir, filename, content)

    with tempfile.TemporaryDirectory(prefix="tram_mib_upload_") as tmpdir:
        persist_mib_source(tmpdir, filename, content)
        try:
            compile_result = await compile_mibs_async(
                [mib_name],
                mib_dir,
                source_dirs=[tmpdir, source_dir, *bundled_source_dirs],
                resolve_missing=resolve_missing,
                remote_cache_dir=source_dir if resolve_missing else None,
                permissive=permissive,
            )
        except MibSupportUnavailable as exc:
            raise HTTPException(status_code=501, detail=str(exc))
        except MibCompileFailure as exc:
            raise HTTPException(
                status_code=500,
                detail=internal_error_detail(
                    logger, exc, message=f"MIB compilation failed for {mib_name}"
                ),
            )

    compiled_after = available_compiled_mibs(mib_dir)
    available_after = compiled_after | available_source_mibs(source_dir)
    for bundled_dir in bundled_source_dirs:
        available_after |= available_source_mibs(bundled_dir)
    classification = _classify_imports(
        mib_name=mib_name,
        imported=imported_mibs,
        builtin_names=compile_result.builtin_names,
        local_available_before=local_available_before,
        compiled_before=compiled_before,
        available_after=available_after,
        compiled_after=compiled_after,
        results=compile_result.results,
    )
    logger.info(
        "MIB uploaded and compiled",
        extra={
            "mib": mib_name,
            "compiled": compile_result.compiled,
            "resolve_missing": resolve_missing,
            "target_status": classification["target_status"],
            "unresolved_imports": classification["unresolved_imports"],
        },
    )
    return {
        "compiled": compile_result.compiled,
        "mib_dir": mib_dir,
        "mib_source_dir": source_dir,
        "results": compile_result.results,
        "resolve_missing": resolve_missing,
        "permissive": permissive,
        "stack": snmp_stack(),
        **classification,
    }


# ── POST /api/mibs/download ──────────────────────────────────────────────────


class MibDownloadRequest(BaseModel):
    names: list[str]


@router.post("/download")
def download_mibs(
    body: MibDownloadRequest,
    permissive: bool = Query(
        False,
        description="When true, enable permissive SMIv2 parsing for non-strict vendor MIBs.",
    ),
) -> dict:
    """Download and compile MIB modules by name from mibs.pysnmp.com.

    Downloads the named modules plus their dependencies and compiles them to
    ``TRAM_MIB_DIR`` while also caching raw ASN.1 sources in the local
    source-store directory. The output format follows the active
    ``TRAM_SNMP_STACK``: Python ``.py`` modules (pysmi, ``legacy``) or tsmi
    JSON IR bundles (``trishul``). Requires internet access at the time of
    the call and the matching compile backend (``tram[mib]`` / ``tram[snmp]``).

    Example request body::

        {"names": ["IF-MIB", "ENTITY-MIB", "HOST-RESOURCES-MIB"]}
    """
    if not body.names:
        raise HTTPException(status_code=400, detail="'names' must be a non-empty list")

    mib_dir = _mib_dir()
    source_dir = mib_source_dir(mib_dir)
    bundled_source_dirs = bundled_mib_source_dirs()
    os.makedirs(mib_dir, exist_ok=True)

    try:
        compile_result = compile_mibs(
            body.names,
            mib_dir,
            source_dirs=[source_dir, *bundled_source_dirs],
            resolve_missing=True,
            remote_cache_dir=source_dir,
            permissive=permissive,
        )
    except MibSupportUnavailable as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    except MibCompileFailure as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(
                logger, exc, message="MIB download/compilation failed"
            ),
        )

    logger.info("MIBs downloaded", extra={"requested": body.names, "compiled": compile_result.compiled})
    return {
        "compiled": compile_result.compiled,
        "mib_dir": mib_dir,
        "mib_source_dir": source_dir,
        "results": compile_result.results,
        "permissive": permissive,
        "stack": snmp_stack(),
    }


# ── GET /api/mibs/{mib_name}/source ──────────────────────────────────────────


@router.get("/{mib_name}/source")
def get_mib_source(mib_name: str):
    """Return raw ASN.1 source for a MIB module when available."""
    from fastapi.responses import PlainTextResponse

    try:
        validate_mib_name(mib_name)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid MIB name: {mib_name!r}")

    mib_dir = _mib_dir()
    source_entries = _scan_source_entries(include_bundled=True, mib_dir=mib_dir)
    entry = source_entries.get(_mib_key(mib_name))
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Raw MIB source '{mib_name}' not found")

    path = entry["path"]
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning(
            "Failed to read MIB source file",
            extra={"mib": mib_name, "error": str(exc)},
        )
        raise HTTPException(status_code=404, detail=f"Raw MIB source '{mib_name}' not found") from exc
    return PlainTextResponse(content)


# ── GET /api/mibs/{mib_name} ─────────────────────────────────────────────────


@router.get("/{mib_name}")
def get_mib(
    mib_name: str,
    format: str = Query("auto", pattern="^(auto|py|json)$"),
):
    """Return a compiled MIB artifact in the requested format.

    Used by worker agents to pull custom MIB files from the manager on
    demand before executing a pipeline.  Standard MIBs baked into the
    image (IF-MIB, ENTITY-MIB, …) are never stored here so a 404 for
    those is expected and handled gracefully by the worker.

    Accepts both dash and underscore naming (e.g. ``IF-MIB`` or ``IF_MIB``).

    v1.5.0 dual-format serving: the pysmi ``.py`` module and the tsmi JSON
    IR bundle for the same MIB may coexist in ``TRAM_MIB_DIR``. ``format``
    selects which is served — ``auto`` (default) prefers ``.py`` and falls
    back to the JSON bundle, ``py`` serves only the ``.py``, ``json`` only
    the bundle. Legacy callers (the web UI, older workers) use ``auto`` and
    are unchanged; workers sync both formats explicitly during the
    escape-hatch period.
    """
    from fastapi.responses import PlainTextResponse

    try:
        validate_mib_name(mib_name)
        candidates = mib_candidates(mib_name)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid MIB name: {mib_name!r}")

    mib_dir = _mib_dir()
    mib_root = Path(mib_dir).resolve()
    py_path: str | None = None
    json_path: str | None = None
    # pysnmp compiles MIB names with dashes replaced by underscores in filenames;
    # tsmi keeps the declared module name. Accept both spellings.
    for candidate in candidates:
        candidate_py_path = (Path(mib_dir) / f"{candidate}.py").resolve()
        if candidate_py_path.parent == mib_root and py_path is None and candidate_py_path.is_file():
            py_path = str(candidate_py_path)
        candidate_json_path = (Path(mib_dir) / f"{candidate}.json").resolve()
        if (
            candidate_json_path.parent == mib_root
            and json_path is None
            and candidate_json_path.is_file()
            and is_mib_bundle_json(str(candidate_json_path))
        ):
            json_path = str(candidate_json_path)

    if format == "py":
        selected = py_path
    elif format == "json":
        selected = json_path
    else:  # auto — prefer the legacy .py, fall back to the JSON bundle
        selected = py_path or json_path

    if selected is None:
        raise HTTPException(status_code=404, detail=f"MIB '{mib_name}' not found")

    with open(selected, "rb") as fh:
        return PlainTextResponse(content=fh.read().decode("utf-8", errors="replace"))


# ── DELETE /api/mibs/{mib_name} ──────────────────────────────────────────────


@router.delete("/{mib_name}")
def delete_mib(mib_name: str) -> dict:
    """Delete compiled and raw-source artifacts for a MIB module."""
    try:
        validate_mib_name(mib_name)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid MIB name: {mib_name!r}")
    mib_dir = _mib_dir()
    source_dir = mib_source_dir(mib_dir)
    deleted = delete_mib_artifacts(mib_name, mib_dir, source_dir)
    if deleted.compiled_files or deleted.source_files:
        logger.info(
            "MIB deleted",
            extra={
                "mib": mib_name,
                "compiled_files": deleted.compiled_files,
                "source_files": deleted.source_files,
            },
        )
        return {
            "deleted": mib_name,
            "compiled_files": deleted.compiled_files,
            "source_files": deleted.source_files,
            "mib_dir": mib_dir,
            "mib_source_dir": source_dir,
        }
    raise HTTPException(status_code=404, detail=f"MIB '{mib_name}' not found in {mib_dir}")
