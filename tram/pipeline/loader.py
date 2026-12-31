"""Pipeline loader — parses YAML with safe post-parse ${VAR:-default} substitution."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import yaml
from pydantic import ValidationError

from tram.core.exceptions import ConfigError
from tram.models.pipeline import PipelineConfig

logger = logging.getLogger(__name__)

# Matches ${VAR} or ${VAR:-default}
_VAR_PATTERN = re.compile(r"\$\{(\w+)(?::-(.*?))?\}")

# Server-internal and secret-bearing environment variables blocked from pipeline YAML expansion
# unless explicitly allowlisted via TRAM_ENV_ALLOWLIST or prefixed with TRAM_PIPE_.
_BLOCKED_ENV_VARS = frozenset({
    "TRAM_API_KEY",
    "TRAM_AUTH_SECRET",
    "TRAM_AUTH_USERS",
    "TRAM_DB_URL",
    "TRAM_INTERNAL_TOKEN",
    "TRAM_AI_API_KEY",
})
_BLOCKED_ENV_PREFIXES = ("TRAM_AUTH_", "TRAM_INTERNAL_")
_BLOCKED_ENV_SUBSTRINGS = (
    "_SECRET",
    "_KEY",
    "_PASSWORD",
    "TOKEN",
    "PASSWORD",
    "PGPASSWORD",
    "DATABASE_URL",
)
_ALLOWED_ENV_PREFIX = "TRAM_PIPE_"


def _env_allowlist() -> set[str]:
    """Return the set of explicitly allowlisted env var names from TRAM_ENV_ALLOWLIST."""
    raw = os.environ.get("TRAM_ENV_ALLOWLIST", "")
    return {entry.strip() for entry in raw.split(",") if entry.strip()}


def _is_server_internal_env_var(var_name: str) -> bool:
    """Return True for TRAM server-internal env vars that are always blocked."""
    upper = var_name.upper()
    if upper in _BLOCKED_ENV_VARS:
        return True
    if any(upper.startswith(prefix) for prefix in _BLOCKED_ENV_PREFIXES):
        return True
    if upper.startswith("TRAM_") and any(token in upper for token in _BLOCKED_ENV_SUBSTRINGS):
        return True
    return False


def _is_env_var_allowed(
    var_name: str,
    allowlist: set[str] | None = None,
    *,
    has_default: bool = False,
    is_set: bool = True,
) -> bool:
    """Return True when *var_name* may be expanded in pipeline YAML.

    Server-internal TRAM vars (``TRAM_API_KEY``, ``TRAM_AUTH_*``, ``TRAM_DB_URL``,
    ``TRAM_INTERNAL_*``, ``TRAM_AI_API_KEY``, etc.) are always blocked unless
    explicitly listed in ``TRAM_ENV_ALLOWLIST`` or prefixed with ``TRAM_PIPE_``.
    Generic secret-named vars (``*_SECRET*``, ``*_KEY*``, ``*_PASSWORD*``) are
    blocked from reading live process environment values unless allowlisted or
    prefixed with ``TRAM_PIPE_`` (unset vars with literal ``:-default`` fallbacks
    still resolve to their literal default without reading the environment).
    """
    if allowlist is None:
        allowlist = _env_allowlist()
    if var_name in allowlist:
        return True
    if var_name.startswith(_ALLOWED_ENV_PREFIX):
        return True
    if _is_server_internal_env_var(var_name):
        return False
    upper = var_name.upper()
    if any(token in upper for token in _BLOCKED_ENV_SUBSTRINGS):
        if is_set or not has_default:
            return False
    return True


def _substitute_env_vars(
    text: str,
    *,
    expanded_values: set[str] | None = None,
    allowlist: set[str] | None = None,
) -> str:
    """Replace ${VAR:-default} placeholders in a string leaf with allowed env var values."""
    if "${" not in text:
        return text
    if allowlist is None:
        allowlist = _env_allowlist()

    def replacer(match: re.Match) -> str:
        var_name = match.group(1)
        default = match.group(2)  # None if no :- was present
        value = os.environ.get(var_name)
        if not _is_env_var_allowed(
            var_name,
            allowlist,
            has_default=(default is not None),
            is_set=(value is not None),
        ):
            raise ConfigError(
                f"Environment variable '{var_name}' is not allowed in pipeline YAML "
                "(add it to TRAM_ENV_ALLOWLIST or use a TRAM_PIPE_ prefix)"
            )
        if value is None:
            if default is not None:
                return default
            raise ConfigError(
                f"Required environment variable '{var_name}' is not set and has no default"
            )
        if expanded_values is not None and value:
            expanded_values.add(value)
        return value

    return _VAR_PATTERN.sub(replacer, text)


def _substitute_node(
    node: object,
    expanded_values: set[str],
    allowlist: set[str],
) -> object:
    """Recursively expand ${VAR:-default} in string leaf values only (never keys or structure)."""
    if isinstance(node, dict):
        return {
            key: _substitute_node(value, expanded_values, allowlist)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_substitute_node(item, expanded_values, allowlist) for item in node]
    if isinstance(node, str):
        return _substitute_env_vars(
            node,
            expanded_values=expanded_values,
            allowlist=allowlist,
        )
    return node


def _redact_expanded_values(message: str, expanded_values: set[str]) -> str:
    """Scrub substituted environment variable values from error messages."""
    if not expanded_values:
        return message
    redacted = message
    for value in sorted(expanded_values, key=len, reverse=True):
        if len(value) >= 4:
            redacted = redacted.replace(value, "***redacted***")
    return redacted


# LibYAML and the Python scanner differ on some input (e.g. tabs in plain
# scalars). Only accelerate the unambiguous, single-line block syntax used
# by many generated pipelines. Everything else keeps the existing parser.
_SIMPLE_BLOCK_LINE = re.compile(
    r" {0,80}(?:\#.*|(?:- )?[A-Za-z_][A-Za-z0-9_.-]{0,127}:"
    r"(?: (?:[A-Za-z0-9_./-]+|\$\{[A-Za-z_][A-Za-z0-9_]*(?::-[A-Za-z0-9_./-]*)?\}"
    r"""|'[^']*'|"[^"\\]*"))?)?"""
)
_C_SAFE_LOADER = getattr(yaml, "CSafeLoader", None)


def _load_yaml(raw_text: str) -> object:
    c_loader = _C_SAFE_LOADER
    # PyYAML permits applications to register constructors/resolvers on
    # SafeLoader alone. Don't silently bypass these application settings.
    if (
        c_loader is not None
        and type(raw_text) is str
        and c_loader.yaml_constructors is yaml.SafeLoader.yaml_constructors
        and c_loader.yaml_multi_constructors is yaml.SafeLoader.yaml_multi_constructors
        and c_loader.yaml_implicit_resolvers is yaml.SafeLoader.yaml_implicit_resolvers
        and c_loader.yaml_path_resolvers is yaml.SafeLoader.yaml_path_resolvers
        and all(
            line.isprintable() and _SIMPLE_BLOCK_LINE.fullmatch(line.rstrip(" "))
            for line in raw_text.split("\n")
        )
    ):
        try:
            return yaml.load(raw_text, Loader=c_loader)
        except yaml.YAMLError:
            # Preserve Python's diagnostics, marks and acceptance on C errors.
            pass
    return yaml.safe_load(raw_text)


def _parse_and_validate(raw_text: str, *, source_label: str | None = None) -> PipelineConfig:
    """Parse YAML first, expand env vars on string leaves only, then validate."""
    try:
        data = _load_yaml(raw_text)
    except yaml.YAMLError as exc:
        if source_label:
            raise ConfigError(f"YAML parse error in {source_label}: {exc}") from exc
        raise ConfigError(f"YAML parse error: {exc}") from exc

    if data is None:
        if source_label:
            raise ConfigError(f"Pipeline file is empty: {source_label}")
        raise ConfigError("Pipeline YAML is empty")

    if not isinstance(data, dict):
        if source_label:
            raise ConfigError(f"Pipeline YAML must be a mapping at the top level in {source_label}")
        raise ConfigError("Pipeline YAML must be a mapping at the top level")

    expanded_values: set[str] = set()
    allowlist = _env_allowlist()
    data = _substitute_node(data, expanded_values, allowlist)

    # Support both wrapped (pipeline: {...}) and flat formats
    if "pipeline" not in data:
        pipeline_data = data
    else:
        pipeline_data = data["pipeline"]

    if not isinstance(pipeline_data, dict):
        if source_label:
            raise ConfigError(f"Pipeline config must be a mapping in {source_label}")
        raise ConfigError("Pipeline config must be a mapping")

    try:
        return PipelineConfig.model_validate(pipeline_data)
    except ValidationError as exc:
        err_text = _redact_expanded_values(str(exc), expanded_values)
        if source_label:
            raise ConfigError(f"Pipeline validation error in {source_label}:\n{err_text}") from exc
        raise ConfigError(f"Pipeline validation error:\n{err_text}") from exc


def load_pipeline(path: str | Path) -> tuple[PipelineConfig, str]:
    """Load and validate a pipeline YAML file.

    Parses YAML first, then performs allowlisted environment variable
    substitution on string leaf values only.

    Args:
        path: Path to the pipeline YAML file.

    Returns:
        Tuple of (validated ``PipelineConfig``, raw YAML text).

    Raises:
        ConfigError: If the file is missing, has invalid YAML, or fails Pydantic validation.
    """
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Pipeline file not found: {path}")

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read pipeline file {path}: {exc}") from exc

    config = _parse_and_validate(raw_text, source_label=str(path))
    logger.info("Loaded pipeline", extra={"pipeline": config.name, "filepath": str(path)})
    return config, raw_text


def load_pipeline_from_yaml(yaml_text: str) -> PipelineConfig:
    """Load a pipeline from a YAML string (used by REST API)."""
    return _parse_and_validate(yaml_text)


def scan_pipeline_dir(pipeline_dir: str | Path) -> list[tuple[PipelineConfig, str]]:
    """Scan a directory for pipeline YAML files and load them all.

    Returns a list of (PipelineConfig, raw_yaml_text) tuples.
    """
    pipeline_dir = Path(pipeline_dir)
    if not pipeline_dir.exists():
        logger.warning("Pipeline directory does not exist: %s", pipeline_dir)
        return []

    results = []
    for yaml_file in sorted(pipeline_dir.glob("*.yaml")) + sorted(pipeline_dir.glob("*.yml")):
        try:
            config, yaml_text = load_pipeline(yaml_file)
            results.append((config, yaml_text))
        except ConfigError as exc:
            logger.error("Failed to load pipeline %s: %s", yaml_file, exc)

    logger.info(
        "Scanned pipeline directory",
        extra={"dir": str(pipeline_dir), "loaded": len(results)},
    )
    return results
