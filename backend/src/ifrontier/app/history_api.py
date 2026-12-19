"""Read-only HTTP surface for observer history, replay and deterministic reviews.

Mount with ``app.include_router(history_api.router)`` from ``app/main.py``
(lead integration; this module does not edit ``main.py``/``api.py``).  Every
route is a ``GET``:

* the observer is always the authenticated player derived from the token
  (never a query parameter); ``/history`` is in ``authz.SENSITIVE_PREFIXES``
  and each handler additionally requires a verified token;
* reads use the room economic clock.  Only ``/history/at`` accepts an
  ``as_of`` replay cutoff, and it is clamped to the room clock; every other
  ``now``/``as_of`` query parameter is rejected;
* no route writes, ticks, advances time, deletes news or changes a fact,
  trade, contract or company state;
* errors are generic: an invisible target and a missing target are
  indistinguishable, and no traceback/path/private content is returned.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

from fastapi import APIRouter, HTTPException, Request

from ifrontier.app.information_support import (
    FORBIDDEN_TIME_QUERY_KEYS,
    GENERIC_NOT_FOUND,
    IDENTITY_CLAIM_KEYS,
    TIME_OVERRIDE_DETAIL,
    enforce_identity_claims,
    map_exception,
    prepare_read,
    require_actor,
)
from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.infra.sqlite.schema_guard import SchemaNotInitializedError
from ifrontier.services import news_history, observer_history
from ifrontier.services.game_time import parse_time_utc

router = APIRouter()

# Query keys that would select another observer/account; never accepted.
_FOREIGN_OBSERVER_KEYS = frozenset(
    {
        "observer",
        "observer_id",
        "account",
        "account_id",
        "as",
        "viewer",
        "viewer_id",
        "for_user",
        "for_account",
        "target_player",
        "target_account",
    }
)
_REPLAY_ALLOWED_TIME_KEYS = frozenset({"as_of"})


def _run_read(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except HTTPException:
        raise
    except news_history.HistoryValidationError as exc:
        raise HTTPException(status_code=400, detail="invalid history request") from exc
    except news_history.HistoryNotFoundError as exc:
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND) from exc
    except SchemaNotInitializedError as exc:
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND) from exc
    except Exception as exc:  # noqa: BLE001 - mapped generically, never leaks internals
        mapped = map_exception(exc)
        raise mapped from exc


def _reject_foreign_observers(request: Request) -> None:
    for key in request.query_params.keys():
        lower = str(key).lower()
        if lower in _FOREIGN_OBSERVER_KEYS or lower in IDENTITY_CLAIM_KEYS:
            raise HTTPException(status_code=400, detail="observer is derived from the token")


def _prepare(request: Request) -> str:
    actor = prepare_read(request)
    _reject_foreign_observers(request)
    return actor


def _prepare_replay(request: Request) -> str:
    """Replay read: only ``as_of`` is accepted among time-like parameters."""
    actor = require_actor(request)
    enforce_identity_claims(actor=actor, query=request.query_params)
    for key in request.query_params.keys():
        lower = str(key).lower()
        if lower in FORBIDDEN_TIME_QUERY_KEYS and lower not in _REPLAY_ALLOWED_TIME_KEYS:
            raise HTTPException(status_code=400, detail=TIME_OVERRIDE_DETAIL)
    _reject_foreign_observers(request)
    return actor


def _query_symbols(request: Request) -> list[str] | None:
    """Comma separated symbols; missing/empty means "no symbol filter"."""
    raw = request.query_params.get("symbols")
    if raw is None:
        return None
    symbols = [part.strip().upper() for part in str(raw).split(",") if part.strip()]
    return sorted(dict.fromkeys(symbols))


def _query_limit(request: Request, default: int, *, maximum: int = news_history.MAX_PAGE) -> int:
    raw = request.query_params.get("limit")
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="invalid limit") from exc
    if value < 1:
        raise HTTPException(status_code=400, detail="invalid limit")
    return min(maximum, value)


def _query_bool(request: Request, name: str, default: bool = False) -> bool:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _query_time(request: Request, name: str) -> str | None:
    raw = request.query_params.get(name)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return parse_time_utc(str(raw).strip(), name=name).isoformat()
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"invalid {name}") from exc


@router.get("/history/current")
async def history_current(request: Request) -> dict[str, Any]:
    """Current important changes, still-valid public state, urgent obligations."""
    observer = _prepare(request)
    symbols = _query_symbols(request)
    topics = _query_limit(request, 3, maximum=5)
    return _run_read(
        lambda: {
            **news_history.get_current_view(
                observer, symbols=symbols, limit_topics=topics
            ),
            "observer": observer,
        }
    )


@router.get("/history/changes")
async def history_changes(request: Request) -> dict[str, Any]:
    """Relevant new changes grouped by source (same-source conflict kept together)."""
    observer = _prepare(request)
    symbols = _query_symbols(request)
    limit = _query_limit(request, 3, maximum=5)
    return _run_read(
        lambda: {
            **news_history.get_changes(observer, symbols=symbols, limit=limit),
            "observer": observer,
        }
    )


@router.get("/history/state")
async def history_state(request: Request) -> dict[str, Any]:
    """Still-valid public state plus the observer's own open orders/positions."""
    observer = _prepare(request)
    symbols = _query_symbols(request)

    def _read() -> dict[str, Any]:
        wanted = set(symbols or [])
        positions = hist_db.observer_positions(observer)
        open_orders = hist_db.observer_open_orders(observer, limit=30)
        wanted |= set(positions) | {str(o.get("symbol") or "").upper() for o in open_orders}
        public = news_history.build_current_state(
            symbols=sorted(wanted) if wanted else None, limit=8
        )
        obligations = observer_history.list_obligations(observer, limit=10)
        return {
            "observer": observer,
            "as_of": public["as_of"],
            "symbols": sorted(wanted),
            "public_state": public,
            "obligations": obligations,
            "open_orders": open_orders,
            "positions": positions,
            "visibility": "OBSERVER",
        }

    return _run_read(_read)


@router.get("/history/items")
async def history_items(request: Request) -> dict[str, Any]:
    """Stable keyset pagination: company / person / event / time."""
    observer = _prepare(request)
    view = str(request.query_params.get("view") or "time").strip().lower()
    target = request.query_params.get("target")
    cursor = request.query_params.get("cursor")
    limit = _query_limit(request, news_history.DEFAULT_PAGE)
    return _run_read(
        lambda: news_history.list_history(
            observer, view=view, target=target, cursor=cursor, limit=limit
        )
    )


@router.get("/history/at")
async def history_at(request: Request) -> dict[str, Any]:
    """Replay what the observer could know at ``as_of`` (never later material)."""
    observer = _prepare_replay(request)
    as_of = _query_time(request, "as_of")
    if as_of is None:
        raise HTTPException(status_code=400, detail="as_of is required")
    cursor = request.query_params.get("cursor")
    later_cursor = request.query_params.get("later_cursor")
    limit = _query_limit(request, news_history.DEFAULT_PAGE)
    include_later = _query_bool(request, "include_later", False)
    symbols = _query_symbols(request)
    return _run_read(
        lambda: news_history.get_known_at(
            observer,
            as_of=as_of,
            symbols=symbols,
            limit=limit,
            cursor=cursor,
            include_later=include_later,
            later_limit=limit,
            later_cursor=later_cursor,
        )
    )


@router.get("/history/experiences")
async def history_experiences(request: Request) -> dict[str, Any]:
    """The observer's own trades, contract events, obligations and open orders."""
    observer = _prepare(request)
    symbols = _query_symbols(request)
    limit = _query_limit(request, 40, maximum=80)

    def _read() -> dict[str, Any]:
        return {
            "observer": observer,
            "as_of": news_history._iso(news_history._now(None)),
            "items": observer_history.list_personal_experiences(
                observer, symbols=symbols, limit=limit
            ),
            "obligations": observer_history.list_obligations(observer, limit=10),
            "open_orders": hist_db.observer_open_orders(observer, limit=20),
            "positions": hist_db.observer_positions(observer),
            "visibility": "OBSERVER",
        }

    return _run_read(_read)


@router.get("/history/chronicle")
async def history_chronicle(request: Request) -> dict[str, Any]:
    """Public chronicle (public facts/broadcasts/company disclosures only)."""
    observer = _prepare(request)
    target = request.query_params.get("target")
    symbols = _query_symbols(request)
    cursor = request.query_params.get("cursor")
    limit = _query_limit(request, news_history.DEFAULT_PAGE)

    def _read() -> dict[str, Any]:
        return {
            **news_history.build_public_chronicle(
                target=target, symbols=symbols, cursor=cursor, limit=limit
            ),
            "observer": observer,
        }

    return _run_read(_read)


@router.get("/history/review")
async def history_review(request: Request) -> dict[str, Any]:
    """Offline deterministic personal review (no LLM, no omniscient ending)."""
    observer = _prepare(request)
    limit = _query_limit(request, 12, maximum=30)
    return _run_read(lambda: news_history.build_personal_review(observer, limit=limit))


@router.get("/history/offline")
async def history_offline(request: Request) -> dict[str, Any]:
    """What changed while away, what is still open and what is urgent."""
    observer = _prepare(request)
    since = _query_time(request, "since")
    cursor = request.query_params.get("cursor")
    limit = _query_limit(request, news_history.DEFAULT_PAGE)
    return _run_read(
        lambda: news_history.build_offline_summary(
            observer, since=since, cursor=cursor, limit=limit
        )
    )
