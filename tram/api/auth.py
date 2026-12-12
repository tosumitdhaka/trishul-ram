"""HMAC-based session tokens, RBAC roles, and API key utilities.

Tokens are signed with a per-process secret and expire after TTL seconds.
All tokens are invalidated on daemon restart (stateless — no token store needed).

Password hashing uses hashlib.scrypt (N=2**14, r=8, p=1) — sufficiently slow
for login flows while remaining dependency-free. The stored format is::

    scrypt$<hex-salt>$<hex-digest>

Legacy ``sha256$`` hashes (produced by TRAM < 1.2.2) are still verified but
new passwords are always stored with the scrypt scheme.

API keys use ``tram_<urlsafe>`` tokens hashed with SHA-256 (``sha256$<hex>``)
for constant-time verification against DB-stored hashes.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import os as _os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Signing secret — shared across cluster nodes via TRAM_AUTH_SECRET env var.
# Falls back to a per-process random (tokens invalidated on restart) when unset.
# ---------------------------------------------------------------------------
_SECRET = _os.environ.get("TRAM_AUTH_SECRET") or secrets.token_hex(32)

# scrypt parameters — deliberately slow to resist offline brute-force attacks.
_SCRYPT_N = 2 ** 14  # CPU/memory cost (16 384)
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

# ---------------------------------------------------------------------------
# RBAC roles & scoping (v1.11.2, GH #63)
# ---------------------------------------------------------------------------
ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
ROLE_ADMIN = "admin"
VALID_ROLES: tuple[str, ...] = (ROLE_VIEWER, ROLE_OPERATOR, ROLE_ADMIN)
ROLE_RANK: dict[str, int] = {
    ROLE_VIEWER: 1,
    ROLE_OPERATOR: 2,
    ROLE_ADMIN: 3,
}

_OPERATOR_PIPELINE_ACTIONS = frozenset({
    "start",
    "stop",
    "restart",
    "pause",
    "resume",
    "run",
})


@dataclass(frozen=True)
class AuthContext:
    """Authenticated caller identity, RBAC role, and optional pipeline scope."""

    actor: str
    role: str = ROLE_ADMIN
    auth_type: str = "anonymous"  # anonymous | legacy_key | api_key | bearer
    allowed_pipelines: tuple[str, ...] | None = None
    key_name: str | None = None


def role_allows(actual_role: str, required_role: str) -> bool:
    """Return True if *actual_role* meets or exceeds *required_role*."""
    return ROLE_RANK.get(actual_role, 0) >= ROLE_RANK.get(required_role, 99)


def pipeline_allowed(
    pipeline_name: str,
    allowed_pipelines: Sequence[str] | None,
) -> bool:
    """Return True if *pipeline_name* matches *allowed_pipelines* (None = unrestricted)."""
    if allowed_pipelines is None:
        return True
    if not allowed_pipelines:
        return False
    return any(fnmatch.fnmatchcase(pipeline_name, pattern) for pattern in allowed_pipelines)


def hash_api_key(raw_key: str) -> str:
    """Return a SHA-256 hash string for a high-entropy API key: ``sha256$<hex>``."""
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    return f"sha256${digest}"


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key returning ``(raw_key, key_prefix, key_hash)``."""
    raw_key = f"tram_{secrets.token_urlsafe(32)}"
    prefix = raw_key[:12]
    return raw_key, prefix, hash_api_key(raw_key)


def required_role_for_request(
    method: str,
    path: str,
    query_params: Mapping[str, str] | None = None,
) -> str:
    """Determine the minimum RBAC role required for *method* and *path*."""
    m = method.upper()
    norm = path.rstrip("/") or "/"

    # Admin-only read & write surfaces
    if norm == "/api/keys" or norm.startswith("/api/keys/"):
        return ROLE_ADMIN
    if norm == "/api/audit" or norm.startswith("/api/audit/"):
        return ROLE_ADMIN

    # Revealing plaintext pipeline secrets requires admin even on GET
    if m == "GET" and norm.startswith("/api/pipelines/") and query_params:
        reveal = str(query_params.get("reveal_secrets", "")).strip().lower()
        if reveal in ("1", "true", "yes", "on"):
            return ROLE_ADMIN

    # Read-only methods default to viewer
    if m in ("GET", "HEAD", "OPTIONS"):
        return ROLE_VIEWER

    # Authenticated self-service password change & WebSocket ticket issuance
    if norm in ("/api/auth/change-password", "/api/auth/ws-ticket"):
        return ROLE_VIEWER

    # Operator-level mutating endpoints
    if norm == "/api/pipelines/dry-run":
        return ROLE_OPERATOR
    if norm.startswith("/api/pipelines/bulk/"):
        bulk_action = norm[len("/api/pipelines/bulk/"):]
        if bulk_action in ("start", "stop", "restart"):
            return ROLE_OPERATOR
        return ROLE_ADMIN
    if norm.startswith("/api/pipelines/"):
        parts = norm[len("/api/pipelines/"):].split("/")
        if len(parts) == 2 and parts[1] in _OPERATOR_PIPELINE_ACTIONS:
            return ROLE_OPERATOR
    if norm.startswith("/api/dlq/") and norm.endswith("/replay"):
        return ROLE_OPERATOR
    if norm in ("/api/connectors/test", "/api/connectors/test-pipeline"):
        return ROLE_OPERATOR
    if norm in ("/api/ai/suggest", "/api/ai/suggest/stream"):
        return ROLE_OPERATOR

    # All other mutations (pipeline CRUD, reload, rollback, alerts CRUD,
    # DLQ delete, daemon stop, cluster drain/resume, AI config, MIBs, schemas)
    return ROLE_ADMIN


def extract_pipeline_scope_target(
    method: str,
    path: str,
    query_params: Mapping[str, str] | None = None,
) -> str | None:
    """Extract the target pipeline name from *path* or *query_params*, if any."""
    norm = path.rstrip("/") or "/"

    if norm.startswith("/api/pipelines/"):
        rest = norm[len("/api/pipelines/"):]
        segment = rest.split("/", 1)[0]
        if segment and segment not in ("dry-run", "reload", "graph", "bulk"):
            return segment

    if query_params:
        if norm in ("/api/runs", "/api/runs/count", "/api/dlq", "/api/stats"):
            pipe = query_params.get("pipeline")
            if pipe:
                return pipe

    return None


def infer_audit_resource(path: str) -> tuple[str, str | None]:
    """Infer ``(resource_type, resource_id)`` from an API request path."""
    norm = path.rstrip("/") or "/"
    if not norm.startswith("/api/"):
        return "unknown", None
    parts = [p for p in norm[len("/api/"):].split("/") if p]
    if not parts:
        return "api", None
    resource_type = parts[0]
    resource_id = parts[1] if len(parts) >= 2 else None
    if resource_type == "pipelines" and resource_id in ("dry-run", "reload", "graph", "bulk"):
        resource_id = None
    return resource_type, resource_id


# ---------------------------------------------------------------------------
# Password & session token helpers
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    """Return a salted scrypt hash string: ``scrypt$<hex-salt>$<hex-digest>``."""
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=bytes.fromhex(salt),
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    ).hex()
    return f"scrypt${salt}${digest}"


def verify_hashed_password(password: str, stored_hash: str) -> bool:
    """Verify *password* against a hash produced by :func:`hash_password`.

    Supports both the current ``scrypt$`` scheme and the legacy ``sha256$``
    scheme so that existing databases are not invalidated by the upgrade.
    """
    try:
        scheme, salt, digest = stored_hash.split("$", 2)
        if scheme == "scrypt":
            expected = hashlib.scrypt(
                password.encode(),
                salt=bytes.fromhex(salt),
                n=_SCRYPT_N,
                r=_SCRYPT_R,
                p=_SCRYPT_P,
                dklen=_SCRYPT_DKLEN,
            ).hex()
        elif scheme == "sha256":
            # Legacy path — still verifiable, but new hashes use scrypt.
            expected = hashlib.sha256(f"{salt}:{password}".encode()).hexdigest()
        else:
            return False
        return hmac.compare_digest(expected, digest)
    except Exception:
        return False


def parse_users(raw: str) -> dict[str, str]:
    """Parse TRAM_AUTH_USERS value: ``user1:pass1,user2:pass2``.

    .. warning::
        Values from TRAM_AUTH_USERS are treated as **plaintext** passwords
        that are hashed on first comparison via :func:`verify_password`.
        For production deployments prefer the ``user_passwords`` database
        table (populated via ``POST /api/auth/users``) which always stores
        scrypt hashes and keeps credentials out of the process environment.
    """
    users: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if ":" in entry:
            u, p = entry.split(":", 1)
            u, p = u.strip(), p.strip()
            if u:
                users[u] = p
    return users


def verify_password(username: str, password: str, users: dict[str, str]) -> bool:
    """Verify *password* for *username* against the in-memory users dict.

    The dict values may be either:
    - A plaintext password (from TRAM_AUTH_USERS env var)
    - A ``scrypt$`` or ``sha256$`` hash (if a pre-hashed value is stored)

    Plaintext values are compared using :func:`hmac.compare_digest` (constant
    time) to prevent timing attacks. Hashed values are verified via
    :func:`verify_hashed_password`.
    """
    stored = users.get(username)
    if stored is None:
        return False
    # Route to the appropriate verification path based on the stored value.
    if stored.startswith(("scrypt$", "sha256$")):
        return verify_hashed_password(password, stored)
    # Plaintext env-var password — constant-time comparison.
    return hmac.compare_digest(stored.encode(), password.encode())


def create_token(
    username: str,
    ttl: int = 28800,
    role: str = ROLE_ADMIN,
    allowed_pipelines: list[str] | None = None,
) -> str:
    """Return a signed token valid for *ttl* seconds (default 8 h)."""
    body: dict = {"u": username, "exp": int(time.time()) + ttl, "r": role}
    if allowed_pipelines is not None:
        body["p"] = list(allowed_pipelines)
    payload = json.dumps(body)
    b64 = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    sig = hmac.new(_SECRET.encode(), b64.encode(), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_token_claims(token: str) -> dict | None:
    """Return token claims dict if valid and unexpired, else None."""
    try:
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(_SECRET.encode(), b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padding = "=" * (4 - len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64 + padding))
        if payload["exp"] < time.time():
            return None
        return {
            "username": payload["u"],
            "role": payload.get("r", ROLE_ADMIN),
            "allowed_pipelines": payload.get("p"),
        }
    except Exception:
        return None


def verify_token(token: str) -> str | None:
    """Return the username if the token is valid and unexpired, else None."""
    claims = verify_token_claims(token)
    return claims["username"] if claims else None


def extract_bearer(request) -> str | None:
    auth = request.headers.get("Authorization", "")
    return auth[7:] if auth.startswith("Bearer ") else None


# ---------------------------------------------------------------------------
# Short-lived HA-safe WebSocket tickets (v1.12.0, GH #62)
# ---------------------------------------------------------------------------
_WS_TICKET_MAX_USED_JTIS = 10_000
_WS_TICKET_USED_JTIS: OrderedDict[str, float] = OrderedDict()
_WS_TICKET_LOCK = threading.Lock()


def create_ws_ticket(
    *,
    actor: str,
    role: str,
    allowed_pipelines: Sequence[str] | None,
    pipeline: str,
    ttl: int = 30,
) -> str:
    """Mint an HMAC-signed, short-lived WebSocket ticket bound to a pipeline."""
    body: dict = {
        "typ": "ws_ticket",
        "actor": actor,
        "role": role,
        "allowed_pipelines": list(allowed_pipelines) if allowed_pipelines is not None else None,
        "pipeline": pipeline,
        "jti": secrets.token_urlsafe(16),
        "exp": int(time.time()) + ttl,
    }
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True)
    b64 = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    sig = hmac.new(_SECRET.encode(), b64.encode(), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_ws_ticket(ticket: str, *, consume: bool = True) -> dict | None:
    """Verify an HMAC-signed WebSocket ticket and enforce best-effort jti replay protection.

    Returns the decoded ticket claims dict on success, or ``None`` if the
    signature is invalid, the ticket has expired, or the ``jti`` was already
    consumed on this replica.
    """
    try:
        b64, sig = ticket.rsplit(".", 1)
        expected = hmac.new(_SECRET.encode(), b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padding = "=" * ((4 - len(b64) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64 + padding))
        if payload.get("typ") != "ws_ticket":
            return None
        now = time.time()
        exp = float(payload["exp"])
        if exp < now:
            return None
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti:
            return None
        pipeline = payload.get("pipeline")
        if not isinstance(pipeline, str) or not pipeline:
            return None

        with _WS_TICKET_LOCK:
            # Evict expired entries from the front in O(1) amortized time
            while _WS_TICKET_USED_JTIS:
                first_key = next(iter(_WS_TICKET_USED_JTIS))
                if _WS_TICKET_USED_JTIS[first_key] < now:
                    _WS_TICKET_USED_JTIS.popitem(last=False)
                else:
                    break
            if jti in _WS_TICKET_USED_JTIS:
                return None
            if consume:
                while len(_WS_TICKET_USED_JTIS) >= _WS_TICKET_MAX_USED_JTIS:
                    _WS_TICKET_USED_JTIS.popitem(last=False)
                _WS_TICKET_USED_JTIS[jti] = exp

        return {
            "actor": payload.get("actor", "anonymous"),
            "role": payload.get("role", ROLE_VIEWER),
            "allowed_pipelines": payload.get("allowed_pipelines"),
            "pipeline": pipeline,
            "jti": jti,
            "exp": exp,
        }
    except Exception:
        return None


def filter_worker_for_scope(
    worker: dict,
    allowed_pipelines: Sequence[str] | None,
) -> dict:
    """Return a shallow copy of a worker telemetry dict filtered by ``allowed_pipelines``.

    Filters ``assigned_pipelines``, ``running_pipelines``, ``running``, and ``streams``
    and recomputes ``active_streams`` and ``active_runs`` to prevent pipeline-name or
    count leakage across scoped API keys.
    """
    w = dict(worker)
    if allowed_pipelines is None:
        return w

    def _filter_items(items) -> list:
        out: list = []
        for item in items or []:
            if isinstance(item, str):
                if pipeline_allowed(item, allowed_pipelines):
                    out.append(item)
            elif isinstance(item, dict):
                pname = item.get("pipeline_name") or item.get("pipeline") or ""
                if pname and pipeline_allowed(pname, allowed_pipelines):
                    out.append(item)
        return out

    for field in ("assigned_pipelines", "running_pipelines", "running", "streams"):
        if field in w:
            w[field] = _filter_items(w[field])

    if "streams" in w or "active_streams" in w:
        w["active_streams"] = len(w.get("streams") or [])
    if "running" in w or "streams" in w or "active_runs" in w:
        running_list = w.get("running") if "running" in w else w.get("running_pipelines")
        w["active_runs"] = len(running_list or []) + len(w.get("streams") or [])
    return w
