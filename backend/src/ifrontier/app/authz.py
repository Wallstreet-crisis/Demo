"""Server-side request authorization for HTTP routes.

The existing API handlers accept actor ids from bodies, paths and query
parameters.  This middleware keeps those handlers backward compatible while
requiring a signed player session token (or the admin token for studio/debug
routes) before a request reaches them.  It is intentionally implemented as a
pure ASGI middleware so the uncommitted handler code in ``api.py`` does not
need to be rewritten.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, unquote

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.responses import JSONResponse

from ifrontier.infra.sqlite import contracts as contracts_db
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.services.auth import (
    AuthError,
    admin_authorized,
    auth_required,
    claim_session,
    same_actor,
    token_from_headers,
    verify_token,
)


router = APIRouter()

ADMIN_PREFIXES = (
    "/debug",
    "/studio",
    "/global/studio",
    "/world-studio",
    "/hosting/debug",
    "/admin",
)
# Legacy world-operator routes living under the player-facing ``/news`` space.
# They are author/system operations, not player actions: with strict auth the
# admin token alone is accepted (and the route handler re-checks it, returning
# 403 to player tokens).  Without an admin token they fall through to the
# normal player-token path so the handler can refuse them explicitly.
OPERATOR_PATHS = frozenset({"/news/tick", "/news/chains/start", "/news/suppress"})
PUBLIC_EXEMPT_PREFIXES = (
    "/auth/",
    "/health",
    "/rooms",
    "/market/",
    "/players/bootstrap",
    "/news/public/",
    "/chat/public/messages",
    "/wealth/public/",
)
SENSITIVE_PREFIXES = (
    "/contracts",
    "/accounts",
    "/orders",
    "/hosting",
    "/settings",
    "/contract-agent",
    "/chat/",
    "/social/",
    "/news/",
    "/players/",
    # Information-economy application routes are always player-authenticated;
    # handlers additionally derive the acting player from the token itself
    # (and never from a body/query identity).
    "/information",
    "/world/",
    # Round 25 observer history: every read is scoped to the authenticated
    # actor derived from the token; never expose another observer's knowledge
    # or the room's hidden truth.
    "/history",
)
ACTOR_FIELD_KEYS = frozenset(
    {
        "actor_id",
        "signer",
        "joiner",
        "proposer",
        "approver",
        "requester_id",
        "sender_id",
        "follower_id",
        "from_actor_id",
        "from_user_id",
        "granter_id",
        "transferred_by",
        "user_id",
        "player_id",
        "buyer_user_id",
        "buyer_id",
        "account_id",
        "author_id",
        "inviter",
        "terminated_by",
        "owner_id",
        "editor_id",
    }
)


class AuthClaimRequest(BaseModel):
    actor_id: str


class AuthClaimResponse(BaseModel):
    actor_id: str
    token: str


class AuthMeResponse(BaseModel):
    actor_id: str


@router.post("/auth/claim")
async def auth_claim(req: AuthClaimRequest, request: Request) -> AuthClaimResponse:
    room = room_id_var.get()
    presented = token_from_headers(dict(request.headers))
    try:
        actor, token = claim_session(req.actor_id, room, presented_token=presented)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return AuthClaimResponse(actor_id=actor, token=token)


@router.get("/auth/me")
async def auth_me(request: Request) -> AuthMeResponse:
    token = token_from_headers(dict(request.headers))
    actor = verify_token(token, room_id_var.get())
    if actor is None:
        raise HTTPException(status_code=401, detail="valid player token required")
    return AuthMeResponse(actor_id=actor)


def _header_map(scope: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_key, raw_value in scope.get("headers") or []:
        try:
            key = raw_key.decode("latin-1").lower()
            value = raw_value.decode("latin-1")
        except Exception:
            continue
        headers[key] = value
    return headers


def _normalized_path(path: str) -> str:
    path = str(path or "/")
    if path.startswith("/api/"):
        return path[4:]
    return path


def _room_for(raw_path: str, headers: dict[str, str]) -> str:
    room = headers.get("x-room-id", "default")
    if not room.strip() or raw_path.startswith("/api/global/") or raw_path.startswith("/global/"):
        room = "default"
    return room


def _join_fields(payload: Any) -> list[Any]:
    values: list[Any] = []
    if isinstance(payload, dict):
        for key in ACTOR_FIELD_KEYS:
            if key in payload:
                value = payload.get(key)
                if value is not None:
                    values.append(value)
    return values


def _contract_allows_actor(contract_id: str, actor: str) -> bool:
    row = contracts_db.get_contract_as_dict(contract_id)
    if row is None:
        return False
    try:
        parties = json.loads(row.get("parties_json") or "[]")
        required = json.loads(row.get("required_signers_json") or "[]")
        invited = json.loads(row.get("invited_parties_json") or "[]")
        signed = json.loads(row.get("signed_parties_json") or "[]")
    except (TypeError, ValueError):
        return False
    candidates = [row.get("creator_id"), *parties, *required, *invited, *signed]
    return any(same_actor(actor, item) for item in candidates if item)


def _pm_allows_actor(thread_id: str, actor: str) -> bool:
    tid = unquote(str(thread_id or ""))
    if not tid.startswith("pm:"):
        return False
    participants = tid[len("pm:") :].split("|")
    if len(participants) != 2:
        return False
    return any(same_actor(actor, participant) for participant in participants)


def _path_actor_checks(method: str, path: str, actor: str) -> tuple[int, str] | None:
    parts = [part for part in path.split("/") if part]
    if not parts:
        return None

    if parts[:2] == ["news", "inbox"] and len(parts) >= 3:
        if not same_actor(actor, unquote(parts[2])):
            return 403, "inbox belongs to another player"
    if parts[:2] == ["news", "ownership"] and method == "GET" and len(parts) == 3:
        if not same_actor(actor, unquote(parts[2])):
            return 403, "ownership list belongs to another player"
    if parts and parts[0] == "contracts" and method == "GET" and len(parts) >= 2:
        contract_id = unquote(parts[1])
        is_detail = len(parts) == 2
        is_rule_events = len(parts) == 3 and parts[2] == "rule_events"
        if contract_id != "list" and (is_detail or is_rule_events):
            if not _contract_allows_actor(contract_id, actor):
                return 403, "contract is private to its parties"
    if parts[0] == "accounts" and len(parts) >= 3 and parts[2] in {"ledger", "valuation"}:
        if not same_actor(actor, unquote(parts[1])):
            return 403, "account data belongs to another player"
    if parts[0] == "players" and len(parts) >= 3 and parts[2] == "account":
        if not same_actor(actor, unquote(parts[1])):
            return 403, "account data belongs to another player"
    if parts[:2] == ["orders", "open"] and len(parts) >= 3:
        if not same_actor(actor, unquote(parts[2])):
            return 403, "orders belong to another player"
    if parts[:2] == ["chat", "threads"] and len(parts) >= 3:
        if not same_actor(actor, unquote(parts[2])):
            return 403, "threads belong to another player"
    if parts[:2] == ["chat", "pm"] and len(parts) >= 4 and parts[3] == "messages":
        if not _pm_allows_actor(parts[2], actor):
            return 403, "private thread is not yours"
    if parts[0] == "hosting" and len(parts) >= 3 and parts[1] != "debug":
        if not same_actor(actor, unquote(parts[1])):
            return 403, "hosting belongs to another player"
    if parts[0] == "settings" and len(parts) >= 3 and parts[1] in {"preferences", "llm"}:
        if parts[2] != "test" and parts[2] != "diagnostics":
            if not same_actor(actor, unquote(parts[2])):
                return 403, "settings belong to another player"
    if parts[:2] == ["contract-agent", "context"] and len(parts) >= 3:
        if not same_actor(actor, unquote(parts[2])):
            return 403, "contract agent context belongs to another player"
    return None


def _authorize_request(
    *,
    method: str,
    path: str,
    query: dict[str, list[str]],
    headers: dict[str, str],
    payload: Any,
    room: str,
) -> tuple[int, str] | None:
    parts = [part for part in path.split("/") if part]
    if method == "OPTIONS":
        return None
    for prefix in ADMIN_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            if not admin_authorized(headers):
                return 403, "studio/debug access requires a valid admin token"
            return None
    if path.rstrip("/") in OPERATOR_PATHS and admin_authorized(headers):
        # Trusted operator call: skip the player token/actor-field checks so an
        # admin client can drive tick/chain-start/suppress with a system or
        # author audit actor.  The route handler independently enforces admin
        # authorization when auth is required.
        return None

    if path == "/auth/claim" or path == "/health":
        return None
    # Room bootstrap and public reads do not require an identity.
    if any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in PUBLIC_EXEMPT_PREFIXES):
        return None
    if path in {"/players", "/players/"} and method == "GET":
        return None
    if method == "GET" and path.startswith("/orders/book/"):
        return None
    if method == "GET" and path == "/auth/me":
        return None

    sensitive = any(
        path == prefix.rstrip("/") or path.startswith(prefix)
        for prefix in SENSITIVE_PREFIXES
    )
    if not sensitive:
        return None

    token = token_from_headers(headers)
    actor = verify_token(token, room)
    if actor is None:
        return 401, "valid player token required"

    # Any actor identity carried by the payload/query must be the token owner.
    for key, values in query.items():
        if key in ACTOR_FIELD_KEYS:
            for value in values:
                if value is not None and not same_actor(actor, value):
                    return 403, "request actor does not match authenticated player"
    for value in _join_fields(payload):
        if value is not None and not same_actor(actor, value):
            return 403, "request actor does not match authenticated player"

    path_error = _path_actor_checks(method, path, actor)
    if path_error is not None:
        return path_error

    return None


class AuthzMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or not auth_required():
            await self.app(scope, receive, send)
            return

        raw_path = str(scope.get("path") or "/")
        path = _normalized_path(raw_path)
        method = str(scope.get("method") or "GET").upper()
        headers = _header_map(scope)

        body = b""
        replayed = False
        if method not in {"GET", "HEAD", "OPTIONS"}:
            chunks: list[bytes] = []
            more = True
            while more:
                message = await receive()
                if message.get("type") != "http.request":
                    break
                chunks.append(message.get("body") or b"")
                more = bool(message.get("more_body"))
            body = b"".join(chunks)
            replayed = True

        payload: Any = None
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception:
                payload = None
        query = parse_qs(str(scope.get("query_string") or b"", "latin-1"))
        room = _room_for(raw_path, headers)

        token = room_id_var.set(room)
        try:
            denial = _authorize_request(
                method=method,
                path=path,
                query=query,
                headers=headers,
                payload=payload,
                room=room,
            )
        finally:
            room_id_var.reset(token)
        if denial is not None:
            status_code, detail = denial
            response = JSONResponse(status_code=status_code, content={"detail": detail})
            await response(scope, receive, send)
            return

        if replayed:
            sent = False

            async def replay() -> dict[str, Any]:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await self.app(scope, replay, send)
        else:
            await self.app(scope, receive, send)
