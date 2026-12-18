"""Shared constants, errors and helpers for the P1.4/P1.5 market modules.

Kept separate from :mod:`ifrontier.services.news_market` so every module stays
under the file-size budget while the inventory service, routes and tests share
one definition of rights normalisation, hashing, actor guarding and offer
helpers.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

from ifrontier.infra.sqlite.db import is_transaction_active, transaction
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.securities import list_securities
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.victory import PlayerStatus, VictoryService

DELIVERY_MODES = ("IMMEDIATE", "MANUAL", "AUTO_CHAIN")
DEFAULT_RIGHTS: Dict[str, Any] = {
    "hold": True,
    "resale": True,
    "cite": True,
    "verify": True,
    "disclose": False,
    "intervene": False,
    "activate": False,
    "intervention_kind": None,
}
INTERVENTION_CREDENTIAL_KIND = "WORLD_INTERVENTION"
SYSTEM_CHAIN_BROADCAST_KINDS = {"MAJOR_EVENT", "WORLD_EVENT", "EARNINGS", "DISCLOSURE"}
CHAIN_TREE_NODE_KEYS = (
    "node_id",
    "kind",
    "text",
    "scheduled_delay_seconds",
    "activation_prob",
    "symbols",
    "tags",
    "truth_payload",
    "parent_node_id",
)


class MarketError(Exception):
    """Domain error carrying an HTTP status and stable machine code."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 409,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.code = str(code)
        self.message = str(message or "")
        self.status_code = int(status_code)
        self.extra = dict(extra or {})
        super().__init__(self.detail())

    def detail(self) -> str:
        return f"{self.code}: {self.message}" if self.message else self.code


# ---------------------------------------------------------------------------
# Small shared helpers (also imported by the inventory service)
# ---------------------------------------------------------------------------


def norm_actor(value: object) -> str:
    return str(value or "").strip().lower()


def now_dt(now: datetime | str | None = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def json_load(raw: object, default: Any = None) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if raw is None or raw == "":
        return {} if default is None else default
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return {} if default is None else default


def json_dump(payload: object) -> str:
    return json.dumps(payload if payload is not None else {}, ensure_ascii=False)


def sha256_payload(payload: object) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def format_text(template: str, symbols: Sequence[str]) -> str:
    symbol_str = ", ".join(str(s) for s in symbols if str(s).strip()) or "某知名企业"
    return str(template or "").replace("{symbol}", symbol_str)


def normalize_symbols(symbols: Optional[Iterable[object]]) -> List[str]:
    out: List[str] = []
    for raw in symbols or []:
        value = str(raw or "").strip().upper()
        if value and value not in out:
            out.append(value)
    return out[:20]


def normalize_rights(raw: object, *, delivery_mode: str) -> Dict[str, Any]:
    source = raw if isinstance(raw, Mapping) else {}
    rights: Dict[str, Any] = {
        "hold": bool(source.get("hold", DEFAULT_RIGHTS["hold"])),
        "resale": bool(source.get("resale", DEFAULT_RIGHTS["resale"])),
        "cite": bool(source.get("cite", DEFAULT_RIGHTS["cite"])),
        "verify": bool(source.get("verify", DEFAULT_RIGHTS["verify"])),
        "disclose": bool(source.get("disclose", DEFAULT_RIGHTS["disclose"])),
        "intervene": bool(source.get("intervene", DEFAULT_RIGHTS["intervene"])),
        "activate": bool(source.get("activate", True)) and str(delivery_mode).upper() == "MANUAL",
        "intervention_kind": None,
    }
    kind = source.get("intervention_kind") or source.get("intervention")
    if isinstance(kind, Mapping):
        kind = kind.get("kind")
    if kind:
        rights["intervention_kind"] = str(kind).strip().upper()
    if not rights["intervention_kind"]:
        rights["intervene"] = False
    return rights


def ensure_actor_can_act(actor: str) -> None:
    """Refuse bankrupt/spectator players (same thresholds as the old route)."""
    player = norm_actor(actor)
    victory = VictoryService()
    try:
        try:
            victory.update_player_settlement(player)
        except Exception:
            pass
        try:
            snapshot = get_snapshot(player)
        except ValueError:
            return
        status = str(snapshot.status or "").strip().upper()
        if status == PlayerStatus.BANKRUPT.value:
            raise MarketError(
                "PLAYER_BANKRUPT",
                "You have gone bankrupt and can only spectate.",
                status_code=403,
            )
        if status == PlayerStatus.SPECTATOR.value:
            raise MarketError(
                "PLAYER_SPECTATOR",
                "You are currently a spectator.",
                status_code=403,
            )
    except MarketError:
        raise
    except Exception:
        return


@contextmanager
def atomic_market_write() -> Iterator[Any]:
    if is_transaction_active():
        yield
    else:
        with transaction():
            yield


def _get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _node_dict(node: Any) -> Dict[str, Any]:
    if isinstance(node, Mapping):
        raw = dict(node)
    elif hasattr(node, "model_dump"):
        raw = dict(node.model_dump())
    else:
        raw = {key: getattr(node, key, None) for key in CHAIN_TREE_NODE_KEYS}
    return {
        "node_id": str(raw.get("node_id") or ""),
        "kind": str(raw.get("kind") or "RUMOR").upper(),
        "text": str(raw.get("text") or ""),
        "scheduled_delay_seconds": int(raw.get("scheduled_delay_seconds") or 0),
        "activation_prob": float(raw.get("activation_prob", 1.0) if raw.get("activation_prob") is not None else 1.0),
        "symbols": list(raw.get("symbols") or []),
        "tags": list(raw.get("tags") or []),
        "truth_payload": dict(raw.get("truth_payload") or {}),
        "parent_node_id": raw.get("parent_node_id"),
    }


def _topo_sort_chain_tree(nodes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_id = {str(n.get("node_id")): n for n in nodes}
    visited: set[str] = set()
    ordered: List[Dict[str, Any]] = []

    def visit(node: Dict[str, Any]) -> None:
        node_id = str(node.get("node_id"))
        if node_id in visited:
            return
        visited.add(node_id)
        parent_id = node.get("parent_node_id")
        if parent_id and str(parent_id) in by_id:
            visit(by_id[str(parent_id)])
        ordered.append(node)

    for node in nodes:
        visit(node)
    return ordered


def _default_symbols() -> List[str]:
    try:
        symbols = [str(s.symbol).upper() for s in list_securities(status="TRADABLE")]
    except Exception:
        symbols = []
    return symbols or ["BLUEGOLD"]


def effective_rights(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Effective rights for a holding in its current lifecycle state.

    A consumed or destroyed holding keeps its history/read stub but can no
    longer be resold, activated or used for world intervention.  A MANUAL
    holding that has not been activated has not delivered its text or its
    intervention right yet, so cite/disclose/intervene are not usable.
    """
    base = normalize_rights(json_load(row.get("rights_json"), {}), delivery_mode=str(row.get("delivery_mode") or "IMMEDIATE"))
    status = str(row.get("status") or "HELD").upper()
    has_variant = bool(row.get("variant_id"))
    out = {
        "hold": bool(base.get("hold")),
        "resale": bool(base.get("resale")),
        "cite": bool(base.get("cite")),
        "verify": bool(base.get("verify")),
        "disclose": bool(base.get("disclose")),
        "intervene": bool(base.get("intervene")),
        "activate": bool(base.get("activate")),
        "intervention_kind": base.get("intervention_kind") or row.get("intervention_kind"),
    }
    if not has_variant:
        out["cite"] = False
        out["disclose"] = False
    if status == "HELD":
        out["intervene"] = False
        out["disclose"] = False
    elif status == "ACTIVE":
        out["activate"] = False
    elif status in {"CONSUMED", "DESTROYED"}:
        out["resale"] = False
        out["activate"] = False
        out["intervene"] = False
    else:
        out["resale"] = False
        out["activate"] = False
        out["intervene"] = False
    if not row.get("credential_id") and status != "HELD":
        # Pending MANUAL intervention is delivered on activation; absent a
        # credential there is nothing to consume.
        out["intervene"] = False
    return out



__all__ = [
    "CHAIN_TREE_NODE_KEYS",
    "DEFAULT_RIGHTS",
    "DELIVERY_MODES",
    "INTERVENTION_CREDENTIAL_KIND",
    "MarketError",
    "SYSTEM_CHAIN_BROADCAST_KINDS",
    "_default_symbols",
    "_get",
    "_node_dict",
    "_topo_sort_chain_tree",
    "atomic_market_write",
    "effective_rights",
    "ensure_actor_can_act",
    "format_text",
    "iso_utc",
    "json_dump",
    "json_load",
    "norm_actor",
    "normalize_rights",
    "normalize_symbols",
    "now_dt",
    "sha256_payload",
    "sha256_text",
]
