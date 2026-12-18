"""Trusted, configurable world actions for single-use intervention credentials.

A market holding that carries an ``intervene`` right (for example the
"world war launch" intelligence card) must actually change world history when
its credential is consumed.  This module is the controlled executor behind that
path.  It is deliberately *not* a scripting layer:

* The action is selected by server-authored offer content only.  The trusted
  configuration lives in the offer's ``content_json`` under ``world_action``
  (top level) or ``content_json.chain_defaults.world_action`` (the shape a
  room scenario/template store item produces through
  ``RoomNewsStoreItemConfig.chain_defaults``).  Player requests can only name
  the already-declared intervention kind; they can never supply fact keys,
  plot cards, participants or publication text.
* ``world_action.v1`` has a closed, reviewed field set (see
  :data:`WORLD_ACTION_FIELDS`).  Unknown fields, unknown action kinds, missing
  configuration and mismatched kinds fail explicitly; they never fall back to
  a simulated receipt on the formal path.
* Every consumed authorization produces an *independent* occurrence: when
  fact keys / the plot instance id are omitted the next sequence number for the
  template is allocated and auto-chained with ``aftermath_of``.  There is no
  global "already happened" lock, and a different authorization cannot claim
  an occurrence whose explicit keys already exist.
* The whole effect runs inside the caller's transaction (the inventory
  service calls it after consuming the credential).  Any failure raises so the
  credential consumption, instance state, receipts, world facts, plot rows,
  publications, news and events roll back together.
* Real effects write: OCCURRED world fact(s) with source/offer/attribution
  metadata, a new ``world_plot_instances`` occurrence (linked to a plot
  candidate when the config names an authored scenario card), the optional
  approved world publication (news card + broadcast) and a
  ``world.action.executed`` event carrying the authoritative server time.

Trusted schema (``world_action.v1``, all fields optional unless noted)::

    {
      "version": 1,
      "kind": "WORLD_WAR_LAUNCH",          # must equal holding's declared kind
      "template_key": "world-war",          # required; instance template
      "participants": ["polity:north"],     # optional labels
      "subject": "world:war",               # fact subject (default fact_prefix)
      "fact_prefix": "world:war",           # auto keys: {prefix}:{seq}:began/armistice
      "fact_kind": "EVENT",
      "scope": ["world:war", "company:AAA"],
      "attributes": {"severity": "global"},
      "occurred_fact_key": "...",           # optional pin; else auto by sequence
      "aftermath_fact_key": "...",          # optional pin; else auto
      "aftermath_of": "auto",               # "auto" | "none" | instance id
      "instance_id": "world-war#1",         # optional pin; else auto {template}#{seq}
      "card_id": "scn:war:1",               # authored scenario news card to link
      "candidate_id": "plot:war:1",         # default plot:{card_id}
      "premises": [{"type": "fact_occurred", "fact_key": "world:war:1:began"}],
      "on_premise_failure": "CANCEL",       # CANCEL | DEFER | SUBSTITUTE
      "defer_seconds": 60,
      "substitute_fact_key": "...",
      "deadline_at": "2026-12-18T00:00:00+00:00",
      "exclusive_group": "...",
      "publication": {                      # omitted/false => no publication
        "summary": "...", "kind": "WORLD_EVENT",
        "symbols": ["AAA"], "tags": ["world_war"],
        "public_attributes": {...}, "approved_by": "host:world-intervention"
      }
    }

Auto-numbered occurrences get distinct fact keys and ``aftermath_of`` chains,
so two holdings with identical config can each start an independent war.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Callable

from ifrontier.infra.sqlite import news_market as market_db
from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.infra.sqlite import world_plot_instances as inst_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.schema_guard import SchemaNotInitializedError
from ifrontier.services.news_market_common import (
    MarketError,
    atomic_market_write,
    iso_utc,
    json_load,
    norm_actor,
    now_dt,
    sha256_payload,
)

#: Event emitted once per executed world action (authoritative occurrence time).
WORLD_ACTION_EVENT = "world.action.executed"

EXECUTED = "EXECUTED"
SIMULATED = "SIMULATED"

#: Action kinds the executor knows how to realise.  Adding a kind here (with
#: its tests) is an explicit code change; a config cannot invent one.
SUPPORTED_WORLD_ACTIONS = frozenset({"WORLD_WAR_LAUNCH"})

WORLD_ACTION_VERSION = 1

#: Closed field set of a ``world_action.v1`` trusted configuration.
WORLD_ACTION_FIELDS = frozenset(
    {
        "version",
        "kind",
        "template_key",
        "participants",
        "subject",
        "fact_prefix",
        "fact_kind",
        "scope",
        "attributes",
        "occurred_fact_key",
        "aftermath_fact_key",
        "aftermath_of",
        "instance_id",
        "card_id",
        "candidate_id",
        "premises",
        "on_premise_failure",
        "defer_seconds",
        "substitute_fact_key",
        "deadline_at",
        "exclusive_group",
        "publication",
    }
)
_PUBLICATION_FIELDS = frozenset(
    {"summary", "kind", "symbols", "tags", "public_attributes", "approved_by"}
)
_CANDIDATE_ONLY_FIELDS = (
    "candidate_id",
    "premises",
    "on_premise_failure",
    "defer_seconds",
    "substitute_fact_key",
    "deadline_at",
    "exclusive_group",
)

_TEMPLATE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,99}$")
_FACT_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_.\-]{0,119}$")
_INSTANCE_SEQUENCE_RE = re.compile(r"#(\d+)$")

#: Deterministic namespace for the executed event id per market instance.
_EVENT_NAMESPACE = "ifrontier:world-action-events"


class WorldActionError(MarketError):
    """Explicit failure of a configured world action (rolls back consumption)."""


# ---------------------------------------------------------------------------
# Schema preparation
# ---------------------------------------------------------------------------


def prepare_schema() -> None:
    """Create the additive world tables when safe (never DDL in a tx).

    The formal room bootstrap and the market HTTP routes call this outside the
    write transaction.  Inside a caller transaction this is a no-op; the write
    path then surfaces a missing table as an explicit ``503`` instead of
    silently committing partial work.
    """
    if is_transaction_active():
        return
    try:
        wf_db.init_world_facts_schema()
    except Exception:  # pragma: no cover - surfaced explicitly on write
        pass
    try:
        inst_db.init_world_plot_instances_schema()
    except Exception:  # pragma: no cover - surfaced explicitly on write
        pass


# ---------------------------------------------------------------------------
# Trusted configuration resolution and validation
# ---------------------------------------------------------------------------


def _error(code: str, message: str, *, status_code: int = 409) -> WorldActionError:
    return WorldActionError(code, message, status_code=status_code)


def extract_world_action_config(offer: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """Return the authored ``world_action`` mapping from an offer row/content.

    Both accepted locations are *server-authored offer content*:

    * ``content_json.world_action`` -- explicit offers / tests;
    * ``content_json.chain_defaults.world_action`` -- store items authored in a
      room scenario or frozen world-template snapshot
      (``RoomNewsStoreItemConfig.chain_defaults``).

    If both are present they must be identical; ambiguity is rejected rather
    than guessing.
    """
    if not isinstance(offer, Mapping):
        return None
    if "content_json" in offer:
        content = json_load(offer.get("content_json"), {})
    else:
        content = offer
    if not isinstance(content, Mapping):
        raise _error("WORLD_ACTION_CONFIG_INVALID", "offer content is not a mapping")
    top = content.get("world_action")
    chain = content.get("chain_defaults")
    nested = chain.get("world_action") if isinstance(chain, Mapping) else None
    if top is not None and nested is not None and top != nested:
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            "offer carries two different world_action configurations",
        )
    config = top if top is not None else nested
    return config if isinstance(config, Mapping) else config


def _require_mapping(value: object, *, name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} must be a mapping")
    return dict(value)


def _clean_text(value: object, *, name: str, max_length: int = 200, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} must be a non-empty string")
    text = value.strip()
    if len(text) > max_length:
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} is too long")
    return text


def _string_list(value: object, *, name: str, max_items: int = 50, max_length: int = 200) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} must contain non-empty strings")
        text = item.strip()
        if len(text) > max_length:
            raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} entry is too long")
        if text not in out:
            out.append(text)
    if len(out) > max_items:
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} has too many entries")
    return out


def _json_mapping(value: object, *, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} must be a mapping")
    mapping = dict(value)
    try:
        json.dumps(mapping, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"{name} is not JSON-serializable") from exc
    return mapping


def _normalize_aftermath_of(value: object) -> str:
    if value is None or value is False:
        return "none"
    if not isinstance(value, str):
        raise _error("WORLD_ACTION_CONFIG_INVALID", "aftermath_of must be auto, none or an instance id")
    text = value.strip()
    if not text:
        raise _error("WORLD_ACTION_CONFIG_INVALID", "aftermath_of must be auto, none or an instance id")
    if text.lower() in {"auto", "none"}:
        return text.lower()
    if len(text) > 200:
        raise _error("WORLD_ACTION_CONFIG_INVALID", "aftermath_of is too long")
    return text


def _normalize_publication(value: object) -> dict[str, Any] | None:
    if value is None or value is False:
        return None
    if value is True:
        return {"kind": "WORLD_EVENT"}
    raw = _require_mapping(value, name="publication")
    unknown = set(raw.keys()) - _PUBLICATION_FIELDS
    if unknown:
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            f"unknown publication field(s): {sorted(unknown)}",
        )
    publication: dict[str, Any] = {
        "summary": _clean_text(raw.get("summary"), name="publication.summary", max_length=1000),
        "kind": (_clean_text(raw.get("kind"), name="publication.kind", max_length=60) or "WORLD_EVENT").upper(),
        "symbols": _string_list(raw.get("symbols"), name="publication.symbols", max_items=20, max_length=32),
        "tags": _string_list(raw.get("tags"), name="publication.tags", max_items=30, max_length=80),
        "public_attributes": _json_mapping(raw.get("public_attributes"), name="publication.public_attributes"),
        "approved_by": _clean_text(raw.get("approved_by"), name="publication.approved_by", max_length=120)
        or "host:world-intervention",
    }
    return publication


def validate_world_action_config(
    raw: Mapping[str, Any], *, declared_kind: str
) -> dict[str, Any]:
    """Validate a trusted ``world_action.v1`` mapping against the holding kind."""
    declared = str(declared_kind or "").strip().upper()
    if not declared:
        raise _error("WORLD_ACTION_NOT_CONFIGURED", "holding does not declare an intervention kind")
    if declared not in SUPPORTED_WORLD_ACTIONS:
        raise _error(
            "WORLD_ACTION_UNSUPPORTED",
            f"world action {declared!r} is not supported by this server",
        )
    config = _require_mapping(raw, name="world_action")
    unknown = set(config.keys()) - WORLD_ACTION_FIELDS
    if unknown:
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            f"unknown world_action field(s): {sorted(unknown)}",
        )
    version = config.get("version", WORLD_ACTION_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != WORLD_ACTION_VERSION:
        raise _error("WORLD_ACTION_CONFIG_INVALID", f"world_action.version must be {WORLD_ACTION_VERSION}")

    configured_kind = config.get("kind")
    if configured_kind is not None:
        configured = _clean_text(configured_kind, name="kind", max_length=80)
        if configured is None or configured.upper() != declared:
            raise _error(
                "WORLD_ACTION_KIND_MISMATCH",
                f"world_action.kind {configured_kind!r} does not match declared action {declared!r}",
            )

    template_key = _clean_text(config.get("template_key"), name="template_key", max_length=100, required=True)
    if not _TEMPLATE_KEY_RE.match(str(template_key)):
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            "template_key must use letters, digits, '_', '-', '.' only",
        )
    fact_prefix = _clean_text(config.get("fact_prefix"), name="fact_prefix", max_length=120) or (
        f"world:{template_key}"
    )
    if not _FACT_PREFIX_RE.match(fact_prefix):
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            "fact_prefix must use letters, digits, ':', '_', '-', '.' only",
        )
    participants = _string_list(
        config.get("participants"), name="participants", max_items=50, max_length=120
    )
    subject = _clean_text(config.get("subject"), name="subject", max_length=200) or fact_prefix
    fact_kind = (_clean_text(config.get("fact_kind"), name="fact_kind", max_length=60) or "EVENT").upper()
    scope = _string_list(config.get("scope"), name="scope", max_items=50, max_length=200)
    attributes = _json_mapping(config.get("attributes"), name="attributes")

    occurred_fact_key = _clean_text(
        config.get("occurred_fact_key"), name="occurred_fact_key", max_length=200
    )
    aftermath_fact_key = _clean_text(
        config.get("aftermath_fact_key"), name="aftermath_fact_key", max_length=200
    )
    if occurred_fact_key and aftermath_fact_key and occurred_fact_key == aftermath_fact_key:
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            "occurred_fact_key and aftermath_fact_key must differ",
        )
    instance_id = _clean_text(config.get("instance_id"), name="instance_id", max_length=200)
    aftermath_of = _normalize_aftermath_of(config.get("aftermath_of", "auto"))

    card_id = _clean_text(config.get("card_id"), name="card_id", max_length=200)
    candidate_id = _clean_text(config.get("candidate_id"), name="candidate_id", max_length=200)
    exclusive_group = _clean_text(
        config.get("exclusive_group"), name="exclusive_group", max_length=200
    )
    on_premise_failure = (
        _clean_text(config.get("on_premise_failure"), name="on_premise_failure", max_length=20)
        or "CANCEL"
    ).upper()
    if on_premise_failure not in {"CANCEL", "DEFER", "SUBSTITUTE"}:
        raise _error(
            "WORLD_ACTION_CONFIG_INVALID",
            "on_premise_failure must be CANCEL, DEFER or SUBSTITUTE",
        )
    defer_seconds = config.get("defer_seconds")
    if defer_seconds is not None:
        if isinstance(defer_seconds, bool) or not isinstance(defer_seconds, int) or defer_seconds <= 0:
            raise _error("WORLD_ACTION_CONFIG_INVALID", "defer_seconds must be a positive integer")
    substitute_fact_key = _clean_text(
        config.get("substitute_fact_key"), name="substitute_fact_key", max_length=200
    )
    if on_premise_failure == "DEFER" and defer_seconds is None:
        raise _error("WORLD_ACTION_CONFIG_INVALID", "DEFER mode requires defer_seconds")
    if on_premise_failure == "SUBSTITUTE" and not substitute_fact_key:
        raise _error("WORLD_ACTION_CONFIG_INVALID", "SUBSTITUTE mode requires substitute_fact_key")
    deadline_raw = config.get("deadline_at")
    deadline_at: str | None = None
    if deadline_raw is not None:
        from ifrontier.services import world_facts

        try:
            deadline_at = iso_utc(world_facts._require_aware(deadline_raw, name="deadline_at"))
        except Exception as exc:
            raise _error("WORLD_ACTION_CONFIG_INVALID", str(exc)) from exc

    premises_raw = config.get("premises")
    premises: list[dict[str, Any]] | None = None
    if premises_raw is not None:
        from ifrontier.services import world_plot

        try:
            premises = world_plot._normalize_premises(premises_raw)
        except Exception as exc:
            raise _error("WORLD_ACTION_CONFIG_INVALID", f"invalid premises: {exc}") from exc

    if card_id is None:
        supplied = [name for name in _CANDIDATE_ONLY_FIELDS if config.get(name) is not None]
        if supplied:
            raise _error(
                "WORLD_ACTION_CONFIG_INVALID",
                f"candidate field(s) {supplied} require card_id",
            )

    publication = _normalize_publication(config.get("publication"))

    return {
        "version": WORLD_ACTION_VERSION,
        "kind": declared,
        "template_key": str(template_key),
        "participants": participants,
        "subject": str(subject),
        "fact_prefix": fact_prefix,
        "fact_kind": fact_kind,
        "scope": scope,
        "attributes": attributes,
        "occurred_fact_key": occurred_fact_key,
        "aftermath_fact_key": aftermath_fact_key,
        "aftermath_of": aftermath_of,
        "instance_id": instance_id,
        "card_id": card_id,
        "candidate_id": candidate_id,
        "premises": premises,
        "on_premise_failure": on_premise_failure,
        "defer_seconds": defer_seconds,
        "substitute_fact_key": substitute_fact_key,
        "deadline_at": deadline_at,
        "exclusive_group": exclusive_group,
        "publication": publication,
    }


def resolve_world_action(
    offer: Mapping[str, Any] | None, *, declared_kind: str
) -> dict[str, Any]:
    """Resolve and validate the trusted world action configured on ``offer``."""
    config = extract_world_action_config(offer)
    if config is None:
        raise _error(
            "WORLD_ACTION_NOT_CONFIGURED",
            f"holding action {str(declared_kind or '').strip().upper() or '<none>'} has no authored world action",
        )
    if not isinstance(config, Mapping):
        raise _error("WORLD_ACTION_CONFIG_INVALID", "world_action must be a mapping")
    return validate_world_action_config(config, declared_kind=declared_kind)


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _unavailable(exc: Exception) -> WorldActionError:
    return _error(
        "WORLD_ACTION_SCHEMA_NOT_READY",
        "world facts/plot tables are not initialized for this room",
        status_code=503,
    )


def _next_auto_occurrence(
    *, template_key: str, fact_prefix: str, explicit_occurred_key: str | None
) -> tuple[int, str]:
    rows = inst_db.list_instances(template_key=template_key)
    sequence = max((int(row.get("sequence") or 0) for row in rows), default=0) + 1
    for _ in range(10000):
        instance_id = f"{template_key}#{sequence}"
        occurred_key = explicit_occurred_key or f"{fact_prefix}:{sequence}:began"
        instance_free = inst_db.get_instance(instance_id) is None
        fact_free = bool(explicit_occurred_key) or wf_db.get_latest_fact_record(occurred_key) is None
        aftermath_free = wf_db.get_latest_fact_record(f"{fact_prefix}:{sequence}:armistice") is None
        if instance_free and fact_free and aftermath_free:
            return sequence, instance_id
        sequence += 1
    raise _error(
        "WORLD_ACTION_OCCURRENCE_CONFLICT",
        "unable to allocate a free occurrence sequence for the configured template",
    )


def _publication_result(effect: Any) -> dict[str, Any] | None:
    if effect is None:
        return None
    return {
        "publication_id": getattr(effect, "publication_id", None),
        "public_fact_id": getattr(effect, "public_fact_id", None),
        "status": getattr(effect, "status", None),
        "relation": getattr(effect, "relation", None),
        "summary": getattr(effect, "summary", None),
        "card_id": getattr(effect, "card_id", None),
        "variant_id": getattr(effect, "variant_id", None),
        "disclosed_at": getattr(effect, "disclosed_at", None),
        "idempotent": bool(getattr(effect, "idempotent", False)),
        "error": getattr(effect, "error", None),
    }


def execute_world_action(
    payload: Mapping[str, Any],
    *,
    news_service: Any = None,
    event_store: Any = None,
    reactor: Callable[[Any], Any] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Execute the trusted world action of one consumed holding, atomically.

    ``payload`` is the internal hook input built by
    :class:`NewsInventoryService` (market instance id, offer id, card id,
    declared kind, actor).  Trusted configuration is always re-read from the
    persisted offer row; anything in ``payload`` other than identifiers is
    ignored.  The caller is expected to already have consumed the credential
    inside the same transaction; on any error this function raises and the
    caller rolls the transaction back.

    A notification/broadcast failure after the world fact is committed is
    representable by the publication result (``BROADCAST_FAILED`` /
    ``REACTION_FAILED``) and is non-fatal: the occurrence, credential and
    publication rows commit and can be retried without re-consuming or
    duplicating the fact.  When ``card_id`` links an authored scenario card,
    that card/delivery/guidance owns the single economic reaction; any
    ``reactor`` passed for the linked action is intentionally suppressed on
    the direct fact report so the same occurrence cannot trigger duplicate bot
    or market-maker reactions.  Standalone actions default to report-only
    (``reactor=None``); RoomEngine does not inject a reactor by default.
    """
    from ifrontier.services import world_facts, world_plot, world_publication
    from ifrontier.services.news import NewsService

    market_instance_id = str(payload.get("instance_id") or "").strip()
    actor_id = norm_actor(payload.get("actor_id"))
    payload_action = str(payload.get("intervention_kind") or payload.get("action") or "").strip().upper()
    if not market_instance_id or not actor_id:
        raise _error("WORLD_ACTION_FAILED", "world action payload lacks instance or actor")

    if news_service is None:
        news_service = NewsService(event_store or SqliteEventStore())
    if event_store is None:
        event_store = SqliteEventStore()
    now_value = now_dt(now)

    with atomic_market_write():
        try:
            instance_row = market_db.get_instance(market_instance_id)
            if instance_row is None:
                raise _error("WORLD_ACTION_INSTANCE_NOT_FOUND", "holding not found or not accessible")
            if norm_actor(instance_row.get("owner_id")) != actor_id:
                raise _error("WORLD_ACTION_INSTANCE_NOT_FOUND", "holding not found or not accessible")
            if str(instance_row.get("status") or "").upper() != "ACTIVE":
                raise _error(
                    "WORLD_ACTION_INSTANCE_NOT_ACTIVE",
                    f"holding is {instance_row.get('status')}",
                )
            declared_kind = str(instance_row.get("intervention_kind") or "").strip().upper()
            if not declared_kind or (payload_action and payload_action != declared_kind):
                raise _error(
                    "WORLD_ACTION_KIND_MISMATCH",
                    "requested action does not match the holding's declared intervention kind",
                )
            offer_id = str(instance_row.get("offer_id") or "")
            offer = market_db.get_offer(offer_id)
            if offer is None:
                raise _error("WORLD_ACTION_OFFER_NOT_FOUND", "the authoring offer is no longer available")
            offer_rights = json_load(offer.get("rights_json"), {})
            if not isinstance(offer_rights, Mapping):
                offer_rights = {}
            if (
                not bool(offer_rights.get("intervene"))
                or str(offer_rights.get("intervention_kind") or "").strip().upper() != declared_kind
            ):
                raise _error(
                    "WORLD_ACTION_OFFER_MISMATCH",
                    "the holding's intervention right does not match its authoring offer",
                )
            content = json_load(offer.get("content_json"), {})
            meta = json_load(offer.get("meta_json"), {})
            if not isinstance(content, Mapping):
                raise _error("WORLD_ACTION_CONFIG_INVALID", "offer content is not a mapping")
            expected_hash = (
                str(meta.get("content_hash") or "") if isinstance(meta, Mapping) else ""
            ) or sha256_payload(dict(content))
            holding_hash = str(instance_row.get("content_hash") or "")
            if holding_hash and expected_hash and holding_hash != expected_hash:
                raise _error(
                    "WORLD_ACTION_OFFER_MISMATCH",
                    "holding content hash does not match its authoring offer",
                )
            config = resolve_world_action(offer, declared_kind=declared_kind)
            template_key = config["template_key"]
            fact_prefix = config["fact_prefix"]
            explicit_occurred = config["occurred_fact_key"]
            explicit_instance = config["instance_id"]

            rows = inst_db.list_instances(template_key=template_key)
            if explicit_instance is not None:
                if inst_db.get_instance(explicit_instance) is not None:
                    raise _error(
                        "WORLD_ACTION_OCCURRENCE_CONFLICT",
                        f"world occurrence {explicit_instance!r} already exists",
                    )
                match = _INSTANCE_SEQUENCE_RE.search(explicit_instance)
                sequence = int(match.group(1)) if match else (
                    max((int(r.get("sequence") or 0) for r in rows), default=0) + 1
                )
                occurrence_instance_id = explicit_instance
            else:
                sequence, occurrence_instance_id = _next_auto_occurrence(
                    template_key=template_key,
                    fact_prefix=fact_prefix,
                    explicit_occurred_key=explicit_occurred,
                )

            occurred_fact_key = explicit_occurred or f"{fact_prefix}:{sequence}:began"
            aftermath_fact_key = config["aftermath_fact_key"] or f"{fact_prefix}:{sequence}:armistice"
            if occurred_fact_key == aftermath_fact_key:
                raise _error(
                    "WORLD_ACTION_CONFIG_INVALID",
                    "the resolved occurrence and aftermath fact keys collide",
                )
            if explicit_occurred is not None and wf_db.get_latest_fact_record(occurred_fact_key) is not None:
                raise _error(
                    "WORLD_ACTION_OCCURRENCE_CONFLICT",
                    f"world fact {occurred_fact_key!r} already exists; refusing to count it twice",
                )
            if explicit_instance is not None and explicit_occurred is None:
                if wf_db.get_latest_fact_record(occurred_fact_key) is not None:
                    raise _error(
                        "WORLD_ACTION_OCCURRENCE_CONFLICT",
                        f"auto fact key {occurred_fact_key!r} already exists for {explicit_instance!r}",
                    )

            aftermath_setting = config["aftermath_of"]
            if aftermath_setting == "auto":
                previous = rows[-1] if rows else None
                aftermath_of = str(previous["instance_id"]) if previous is not None else None
            elif aftermath_setting == "none":
                aftermath_of = None
            else:
                aftermath_of = aftermath_setting
                if inst_db.get_instance(aftermath_of) is None:
                    raise _error(
                        "WORLD_ACTION_CONFIG_INVALID",
                        f"aftermath_of references unknown instance {aftermath_of!r}",
                    )
            if aftermath_of == occurrence_instance_id:
                raise _error(
                    "WORLD_ACTION_CONFIG_INVALID",
                    "aftermath_of cannot reference the occurrence being created",
                )

            credential_id = str(instance_row.get("credential_id") or "")
            # Defence in depth: the hook only realises an effect after *this*
            # holder's credential was consumed in the current transaction.  A
            # direct/stray hook call cannot start a war with a live credential.
            credential_row = get_connection().execute(
                "SELECT status, holder_id FROM rights WHERE credential_id = ?",
                (credential_id,),
            ).fetchone()
            if (
                not credential_id
                or credential_row is None
                or str(credential_row["status"] or "").strip().upper() != "USED"
                or norm_actor(credential_row["holder_id"]) != actor_id
            ):
                raise _error(
                    "WORLD_ACTION_NOT_AUTHORIZED",
                    "intervention credential has not been consumed by this holder",
                )
            holding_card_id = str(instance_row.get("card_id") or "")
            scenario_card_id = config["card_id"]
            candidate_id = config["candidate_id"] or (
                f"plot:{scenario_card_id}" if scenario_card_id else None
            )
            source_ref = f"world_action:{market_instance_id}:{declared_kind}:{occurred_fact_key}"
            provenance = {
                "source": "market_inventory.world_intervention",
                "action": declared_kind,
                "intervention_kind": declared_kind,
                "market_instance_id": market_instance_id,
                "market_card_id": holding_card_id,
                "market_offer_id": offer_id,
                "offer_content_hash": expected_hash,
                "actor_id": actor_id,
                "credential_id": credential_id,
                "world_template_key": template_key,
                "plot_instance_id": occurrence_instance_id,
                "plot_instance_sequence": sequence,
                "aftermath_of": aftermath_of,
                "scenario_card_id": scenario_card_id,
                "participants": list(config["participants"]),
            }
            attributes = {**config["attributes"], **provenance}
            evidence = {
                "source_ref": source_ref,
                "market_instance_id": market_instance_id,
                "offer_id": offer_id,
                "credential_id": credential_id,
                "holding_card_id": holding_card_id,
                "plot_instance_id": occurrence_instance_id,
                "candidate_id": candidate_id,
                "action": declared_kind,
            }

            try:
                fact_result = world_facts.record_fact(
                    occurred_fact_key,
                    kind=config["fact_kind"],
                    subject=config["subject"],
                    occurred_at=now_value,
                    scope=config["scope"],
                    attributes=attributes,
                    evidence=evidence,
                    source_type=world_facts.SOURCE_HOST_EVENT,
                    source_ref=source_ref,
                    now=now_value,
                )
            except world_facts.WorldFactConflictError as exc:
                raise _error("WORLD_ACTION_FACT_CONFLICT", str(exc)) from exc
            except world_facts.WorldFactError as exc:
                raise _error("WORLD_ACTION_FACT_REJECTED", str(exc)) from exc
            if not fact_result.applied:
                raise _error(
                    "WORLD_ACTION_OCCURRENCE_CONFLICT",
                    f"world fact {occurred_fact_key!r} already existed; no new occurrence was created",
                )

            instance_attributes = {
                "world_action": declared_kind,
                "offer_id": offer_id,
                "market_instance_id": market_instance_id,
                "actor_id": actor_id,
                "scenario_card_id": scenario_card_id,
                "candidate_id": candidate_id,
            }
            instance_spec = {
                "template_key": template_key,
                "instance_id": occurrence_instance_id,
                "participants": list(config["participants"]),
                "aftermath_of": aftermath_of,
                "occurred_fact_key": occurred_fact_key,
                "aftermath_fact_key": aftermath_fact_key,
                "attributes": instance_attributes,
            }
            try:
                if scenario_card_id:
                    premises = (
                        list(config["premises"])
                        if config["premises"] is not None
                        else [{"type": "fact_occurred", "fact_key": occurred_fact_key}]
                    )
                    world_plot.register_candidate(
                        card_id=scenario_card_id,
                        candidate_id=candidate_id,
                        premises=premises,
                        on_premise_failure=config["on_premise_failure"],
                        defer_seconds=config["defer_seconds"],
                        substitute_fact_key=config["substitute_fact_key"],
                        deadline_at=config["deadline_at"],
                        exclusive_group=config["exclusive_group"],
                        instance=instance_spec,
                        now=now_value,
                    )
                else:
                    inst_db.allocate_instance(
                        spec=instance_spec,
                        card_id="",
                        candidate_id=f"intervention:{occurrence_instance_id}",
                        now_iso=iso_utc(now_value),
                    )
            except world_facts.WorldFactError as exc:
                raise _error("WORLD_ACTION_PLOT_REJECTED", str(exc)) from exc
            except inst_db.WorldPlotInstanceError as exc:
                raise _error("WORLD_ACTION_PLOT_REJECTED", str(exc)) from exc
            except SchemaNotInitializedError as exc:
                raise _unavailable(exc) from exc

            publication_info: dict[str, Any] | None = None
            publication_cfg = config["publication"]
            if publication_cfg is not None:
                try:
                    published = world_publication.publish_fact(
                        occurred_fact_key,
                        summary=publication_cfg.get("summary"),
                        kind=publication_cfg.get("kind") or "WORLD_EVENT",
                        symbols=publication_cfg.get("symbols") or None,
                        tags=publication_cfg.get("tags") or None,
                        public_attributes=publication_cfg.get("public_attributes") or None,
                        approved_by=publication_cfg.get("approved_by") or "host:world-intervention",
                        news_service=news_service,
                        event_store=event_store,
                        reactor=reactor if not scenario_card_id else None,
                        now=now_value,
                        disclosed_at=now_value,
                        actor_id="system",
                    )
                except Exception as exc:
                    raise _error(
                        "WORLD_ACTION_PUBLICATION_FAILED",
                        f"world publication failed: {exc}",
                        status_code=500,
                    ) from exc
                # Fact/credential/publication rows commit together even when
                # the optional notification or bot reaction failed.  Only a
                # hard publication failure (no persisted report) rolls back;
                # BROADCAST_FAILED/REACTION_FAILED can be retried later.
                if str(published.status) not in {
                    "PUBLISHED",
                    "ALREADY_PUBLISHED",
                    "BROADCAST_FAILED",
                    "REACTION_FAILED",
                }:
                    raise _error(
                        "WORLD_ACTION_PUBLICATION_FAILED",
                        f"world publication ended as {published.status}: {published.error or 'unknown error'}",
                        status_code=500,
                    )
                publication_info = _publication_result(published)

            candidate_outcome: str | None = None
            if scenario_card_id:
                try:
                    world_plot.advance_plot(
                        now=now_value,
                        event_store=event_store,
                        news_service=news_service,
                        candidate_ids=[candidate_id],
                    )
                except SchemaNotInitializedError as exc:
                    raise _unavailable(exc) from exc
                except Exception as exc:
                    raise _error(
                        "WORLD_ACTION_PLOT_FAILED",
                        f"plot advancement failed: {exc}",
                    ) from exc
                evaluated = world_plot.evaluate_candidates(
                    now=now_value, candidate_ids=[candidate_id]
                )
                if not evaluated:
                    raise _error(
                        "WORLD_ACTION_PLOT_FAILED",
                        "registered plot candidate disappeared before evaluation",
                    )
                # ``evaluate_candidates`` reports decisions (READY/WAIT/...) for
                # pending cards and outcomes for terminal ones; read the stored
                # progress row for the canonical outcome after advancement.
                stored_candidate = wf_db.get_plot_candidate(candidate_id) or {}
                candidate_outcome = str(stored_candidate.get("outcome") or "")
                if not candidate_outcome:
                    raise _error(
                        "WORLD_ACTION_PLOT_FAILED",
                        "plot candidate has no recorded outcome after advancement",
                    )
                if candidate_outcome in {"CANCELLED", "SUBSTITUTED", "FAILURE"}:
                    raise _error(
                        "WORLD_ACTION_PREMISE_FAILED",
                        f"configured plot candidate {candidate_id} ended as {candidate_outcome}",
                    )
            else:
                inst_db.update_instance_status_by_candidate(
                    f"intervention:{occurrence_instance_id}",
                    "OCCURRED",
                    updated_at=iso_utc(now_value),
                )
                candidate_outcome = "OCCURRED"

            stored_instance = inst_db.get_instance(occurrence_instance_id) or {}
            now_iso = iso_utc(now_value)
            event_id = _action_event_id(market_instance_id, declared_kind)
            event_payload = {
                "action": declared_kind,
                "intervention_kind": declared_kind,
                "market_instance_id": market_instance_id,
                "market_card_id": holding_card_id,
                "offer_id": offer_id,
                "actor_id": actor_id,
                "credential_id": credential_id,
                "occurred_at": now_iso,
                "occurred_fact_key": occurred_fact_key,
                "occurred_fact_record_id": fact_result.record_id,
                "aftermath_fact_key": aftermath_fact_key,
                "plot_instance_id": occurrence_instance_id,
                "plot_instance_sequence": int(stored_instance.get("sequence") or sequence),
                "aftermath_of": stored_instance.get("aftermath_of", aftermath_of),
                "candidate_id": candidate_id,
                "candidate_outcome": candidate_outcome,
                "scenario_card_id": scenario_card_id,
                "publication": publication_info,
            }
            try:
                envelope = world_facts._append_event(
                    event_store,
                    event_id=event_id,
                    event_type=WORLD_ACTION_EVENT,
                    occurred_at=now_value,
                    correlation_id=None,
                    actor_id=actor_id,
                    payload=event_payload,
                )
            except SchemaNotInitializedError as exc:
                raise _unavailable(exc) from exc

            return {
                "action": declared_kind,
                "intervention_kind": declared_kind,
                "status": EXECUTED,
                "simulated": False,
                "executed": True,
                "effect_ref": f"world:{declared_kind}:{market_instance_id}",
                "recorded_at": now_iso,
                "occurred_at": now_iso,
                "occurred_fact_key": fact_result.fact_key,
                "occurred_fact_record_id": fact_result.record_id,
                "occurred_fact_version": fact_result.version,
                "aftermath_fact_key": aftermath_fact_key,
                "plot_instance_id": occurrence_instance_id,
                "plot_instance_sequence": int(stored_instance.get("sequence") or sequence),
                "aftermath_of": stored_instance.get("aftermath_of", aftermath_of),
                "candidate_id": candidate_id,
                "candidate_outcome": candidate_outcome,
                "scenario_card_id": scenario_card_id,
                "publication": publication_info,
                "event_id": str(envelope.event_id),
                "world_event_id": str(envelope.event_id),
                "market_instance_id": market_instance_id,
                "offer_id": offer_id,
                "credential_id": credential_id,
                "source": "offer_world_action",
                "source_ref": source_ref,
                "facts": [
                    {
                        "fact_key": fact_result.fact_key,
                        "record_id": fact_result.record_id,
                        "version": fact_result.version,
                        "status": fact_result.current_status,
                        "occurred_at": now_iso,
                    }
                ],
            }
        except WorldActionError:
            raise
        except SchemaNotInitializedError as exc:
            raise _unavailable(exc) from exc
        except Exception as exc:
            raise _error(
                "WORLD_ACTION_FAILED",
                f"world action failed: {exc}",
                status_code=500,
            ) from exc


def _action_event_id(market_instance_id: str, action_kind: str) -> Any:
    from uuid import NAMESPACE_URL, uuid5

    return uuid5(NAMESPACE_URL, f"{_EVENT_NAMESPACE}:{market_instance_id}:{action_kind}")


def simulated_effect(
    *, action_kind: str, market_instance_id: str, offer_id: str | None, recorded_at: str
) -> dict[str, Any]:
    """Explicit non-formal fallback receipt (never used by the HTTP route)."""
    return {
        "action": action_kind,
        "intervention_kind": action_kind,
        "status": SIMULATED,
        "simulated": True,
        "executed": False,
        "effect_ref": f"world:simulated:{action_kind}:{market_instance_id}",
        "market_instance_id": market_instance_id,
        "offer_id": offer_id,
        "recorded_at": recorded_at,
        "note": "explicit non-formal fallback: no world fact, plot instance, news or event was written",
    }


def build_world_hook(
    *,
    news_service: Any = None,
    event_store: Any = None,
    reactor: Callable[[Any], Any] | None = None,
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """Return a room-scoped hook for :class:`NewsInventoryService`.

    The returned callable executes the configured world action for one consumed
    holding.  ``RoomEngine`` installs it as ``world_intervention_hook`` so every
    formal HTTP consume runs the real effect inside the credential transaction.
    """

    def _hook(payload: Mapping[str, Any]) -> dict[str, Any]:
        return execute_world_action(
            payload,
            news_service=news_service,
            event_store=event_store,
            reactor=reactor,
        )

    return _hook


def effect_is_simulated(effect: Mapping[str, Any]) -> bool:
    """True when a hook receipt claims simulation instead of a real effect."""
    if bool(effect.get("simulated")):
        return True
    status = str(effect.get("status") or "").strip().upper()
    return status in {"SIMULATED", "MOCK", "FAKE", "SKIPPED", "NOT_EXECUTED", "FAILED"}


def effect_is_real_success(effect: Mapping[str, Any]) -> bool:
    """Formal-path accept predicate: clearly executed, not simulated/failed.

    A custom hook is trusted code, but it must not be able to turn an arbitrary
    failure status into ``EXECUTED`` by merely setting ``simulated`` to false.
    The production executor returns ``status=EXECUTED, executed=true``; legacy
    successful hooks returned ``status=EXECUTED`` (without ``executed``).
    """
    if not isinstance(effect, Mapping):
        return False
    if effect_is_simulated(effect):
        return False
    if effect.get("executed") is False:
        return False
    status = str(effect.get("status") or "").strip().upper()
    if status in {"EXECUTED", "OK", "COMPLETED", "SUCCESS"}:
        return True
    return not status and effect.get("executed") is True


__all__ = [
    "EXECUTED",
    "SIMULATED",
    "SUPPORTED_WORLD_ACTIONS",
    "WORLD_ACTION_EVENT",
    "WORLD_ACTION_FIELDS",
    "WorldActionError",
    "build_world_hook",
    "effect_is_simulated",
    "effect_is_real_success",
    "execute_world_action",
    "extract_world_action_config",
    "prepare_schema",
    "resolve_world_action",
    "simulated_effect",
    "validate_world_action_config",
]
