"""Player session tokens for the HTTP/WS boundary.

The project is a local multiplayer game without passwords.  A player claims
their existing account once per room; the server returns an HMAC-signed token
bound to (room, account).  Subsequent requests must present that token instead
of trusting an ``actor_id`` supplied in the request body or query string.

Production rooms should set ``IF_AUTH_SECRET`` (random, stable across restarts)
and ``IF_ADMIN_TOKEN`` (studio/debug routes).  ``IF_AUTH_REQUIRED=0`` is a
development/testing compatibility switch only; it must not be enabled for
multiplayer rooms.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from uuid import uuid4

from ifrontier.infra.sqlite import auth as auth_db
from ifrontier.infra.sqlite.db import get_connection


AUTH_HEADER = "x-player-token"
ADMIN_HEADER = "x-admin-token"
RESERVED_PREFIXES = (
    "system:",
    "bot:",
    "gm:",
    "project:",
    "external:",
    "mm:",
    "market_maker:",
    "registry:",
    "attestation:",
)
RESERVED_IDS = {
    "author",
    "system",
    "gm",
    "mm",
    "market_maker",
    "registry",
    "user:author",
    "user:system",
    "user:gm",
    "user:mm",
    "user:market_maker",
    "user:registry",
}


class AuthError(ValueError):
    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


def auth_required() -> bool:
    raw = str(os.getenv("IF_AUTH_REQUIRED") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _secret() -> bytes:
    raw = (
        os.getenv("IF_AUTH_SECRET")
        or os.getenv("IF_SETTINGS_MASTER_KEY")
        or "information-frontier-dev-only-key"
    )
    return hashlib.sha256(str(raw).encode("utf-8")).digest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def identity_variants(value: object) -> set[str]:
    """Exact identity aliases: ``alice`` and ``user:alice`` are the same player."""
    raw = str(value or "").strip().lower()
    if not raw:
        return set()
    variants = {raw}
    if raw.startswith("user:"):
        plain = raw[len("user:") :]
        if plain:
            variants.add(plain)
    elif ":" not in raw:
        variants.add(f"user:{raw}")
    return variants


def same_actor(a: object, b: object) -> bool:
    return bool(identity_variants(a) & identity_variants(b))


def is_reserved_identity(value: object) -> bool:
    """True for internal service identities that no player session may use.

    Checking only the raw string missed aliases such as ``gm`` ->
    ``user:gm`` and ``gm:audit`` -> ``user:gm:audit``.  Every alias is
    checked here and ``verify_token`` also rejects tokens whose subject is
    reserved, so a token issued before this hardening cannot impersonate a
    trusted system actor.
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return False
    for variant in identity_variants(raw):
        if variant in RESERVED_IDS:
            return True
        if variant.startswith(RESERVED_PREFIXES):
            return True
        if variant.startswith("user:"):
            inner = variant[len("user:") :]
            if inner in RESERVED_IDS or inner.startswith(RESERVED_PREFIXES):
                return True
    return False


def issue_token(actor_id: str, room_id: str) -> str:
    now = int(time.time())
    ttl = int(float(os.getenv("IF_AUTH_TTL_SECONDS") or 30 * 24 * 3600))
    payload = {
        "v": 1,
        "room": str(room_id),
        "sub": str(actor_id),
        "iat": now,
        "exp": now + max(60, ttl),
        "jti": str(uuid4()),
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = _b64encode(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_token(token: str | None, room_id: str) -> str | None:
    if not token or "." not in token:
        return None
    body, sig = token.split(".", 1)
    expected = _b64encode(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64decode(body).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    if str(payload.get("room") or "") != str(room_id):
        return None
    try:
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
    except Exception:
        return None
    subject = payload.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        return None
    subject = subject.strip().lower()
    if is_reserved_identity(subject):
        return None
    return subject


def resolve_claimable_actor(actor_id: str) -> str:
    raw = str(actor_id or "").strip().lower()
    if not raw:
        raise AuthError("actor_id is required", status_code=400)
    if is_reserved_identity(raw):
        raise AuthError("this identity is reserved", status_code=403)
    candidates = [raw] if raw.startswith("user:") else [f"user:{raw}", raw]
    conn = get_connection()
    for candidate in candidates:
        row = conn.execute(
            "SELECT account_id, owner_type FROM accounts WHERE account_id = ?",
            (candidate,),
        ).fetchone()
        if row is None:
            continue
        account_id = str(row["account_id"]).strip().lower()
        if str(row["owner_type"] or "").strip().lower() != "user":
            continue
        if account_id in RESERVED_IDS or account_id.startswith(RESERVED_PREFIXES):
            continue
        return account_id
    raise AuthError("unknown player account", status_code=404)


def claim_session(
    actor_id: str,
    room_id: str,
    *,
    presented_token: str | None = None,
) -> tuple[str, str]:
    """First-claim an existing player account and return a signed session token."""
    auth_db.init_auth_schema()
    actor = resolve_claimable_actor(actor_id)
    existing = auth_db.get_claim(actor)
    claimed_now = False
    if existing is None:
        claimed_now = auth_db.try_insert_claim(actor)
        if not claimed_now:
            existing = auth_db.get_claim(actor)
    if existing is not None or not claimed_now:
        current = verify_token(presented_token, room_id)
        if current is None or not same_actor(current, actor):
            raise AuthError("player identity is already claimed", status_code=403)
    return actor, issue_token(actor, room_id)


def admin_authorized(headers: dict[str, str] | None) -> bool:
    expected = str(os.getenv("IF_ADMIN_TOKEN") or "").strip()
    if not expected:
        return False
    actual = ""
    for key, value in (headers or {}).items():
        if str(key).lower() == ADMIN_HEADER:
            actual = str(value or "").strip()
            break
    return bool(actual) and hmac.compare_digest(actual, expected)


def token_from_headers(headers: dict[str, str] | None) -> str | None:
    for key, value in (headers or {}).items():
        lk = str(key).lower()
        if lk == AUTH_HEADER and value:
            return str(value).strip()
        if lk == "authorization":
            raw = str(value or "").strip()
            if raw.lower().startswith("bearer "):
                return raw[7:].strip()
    return None
