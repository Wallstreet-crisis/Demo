"""Limited, authorized fact verification and read-only investigation (设计 18 E01/E02).

Public API (server-internal; no HTTP route is added here):

* ``verify_fact(fact_type, observer, target, *, period=None, as_of=None)`` and
  concrete wrappers ``verify_asset_transfer``, ``verify_account_payment``,
  ``verify_contract_execution``, ``verify_right_validity``,
  ``verify_right_usage``, ``verify_statement_issued``,
  ``verify_news_publication``, ``verify_company_registration`` and
  ``verify_world_event``;
* ``investigate(observer, subject, ...)`` / ``trace_subject`` for bounded,
  read-only leads from existing economic traces.

Every result is JSON-safe and carries the fact type, deterministic query id,
canonical object, period, as-of knowledge cutoff, status, coverage and
provenance (source type/identity, occurrence/observation/acquisition/disclosure
times, visibility/authorization scope and version/correction links).

Status semantics
----------------
``CONFIRMED``
    The queried occurrence/state is verified true with sufficient evidence.
``CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE``
    A complete, authorized registry/ledger/event record covers the explicit
    window and shows the occurrence did not happen.  Never returned merely
    because a limited news/chat/attestation search found nothing.
``CONFIRMED_NOT_VALID``
    A state predicate (RIGHT validity at ``as_of``) is deterministically false.
``CHECKED_NOT_FOUND``
    Limited records were searched and nothing was found; no absolute negative.
``INSUFFICIENT_EVIDENCE``
    Material exists but cannot settle the question (legacy event without
    evidence, unresolved logical time, unattributed cash outflow, conflict...).
``RECORD_UNAVAILABLE`` / ``UNAUTHORIZED`` / ``NOT_YET_DUE``
    Missing source or plugin, generic denial (identical for unauthorized and
    non-existent targets), or the requested period/target is not due by ``as_of``.

``observer`` is the authenticated, server-derived identity.  There is no
client self-assertion path here; HTTP callers must supply the session subject
resolved by the server.  The functions never write to SQLite, append events,
advance a clock, call a model or mutate any object.

Implementation is split by fact domain; this module remains the stable public
entry point and re-exports every public function and symbol:

* ``fact_verification_core`` -- shared read-only helpers (statuses, period,
  result shaping, contract context/settlement and ledger move attribution);
* ``fact_verification_contracts`` -- contract execution and settlement views;
* ``fact_verification_accounts`` -- account payment facts;
* ``fact_verification_rights_assets`` -- RIGHT validity/usage and asset transfer;
* ``fact_verification_news_company`` -- news publication and company registration;
* ``fact_verification_plugins`` -- attestation statement and world-event adapters;
* ``evidence_primitives`` / ``evidence_sources`` -- read-only sources, period and
  provenance primitives, and the plugin adapter registry.

``investigate``/``trace_subject`` stay here as the bounded read-only
investigation entry points.
"""
from __future__ import annotations

from typing import Any, Mapping

from ifrontier.services import evidence_sources as ev
from ifrontier.services.evidence_sources import (
    AdapterNotAvailable,
    FactQueryError,
    SourceUnavailable,
    build_result,
    make_coverage,
)
from ifrontier.services.fact_verification_core import (
    _UNAVAIL,
    _UNSUP,
    _TARGET_KEYS,
    _time_args,
    _contract_context,
    _contract_state_at,
    _collect_settlements,
)
from ifrontier.services.fact_verification_accounts import verify_account_payment
from ifrontier.services.fact_verification_contracts import verify_contract_execution
from ifrontier.services.fact_verification_news_company import (
    _public_disclosures,
    verify_company_registration,
    verify_news_publication,
)
from ifrontier.services.fact_verification_plugins import (  # noqa: F401 - compatibility re-exports
    _SAFE_CLAIM_FIELDS,
    _WORLD_INTERNAL_FIELDS,
    _WORLD_PUBLIC_FIELDS,
    verify_statement_issued,
    verify_world_event,
)
from ifrontier.services.fact_verification_rights_assets import (
    verify_asset_transfer,
    verify_right_usage,
    verify_right_validity,
)

# ---------------------------------------------------------------------------
# Dispatch and investigation
# ---------------------------------------------------------------------------


def verify_fact(
    fact_type: str, observer: object, target: Mapping[str, Any] | None = None, *,
    period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    """Generic dispatcher for authorized limited fact verification."""
    ft = str(fact_type or "").strip().lower()
    target = dict(target or {})
    if ft not in ev.FACT_TYPES:
        as_of_dt, period_obj = _time_args(period, as_of)
        return build_result(
            fact_type=ft, observer=observer, target=target, period=period_obj, as_of=as_of_dt,
            status=_UNSUP, reason_code="unsupported_fact_type", detail={"supported": list(ev.FACT_TYPES)},
            provenance=[], coverage=make_coverage(scope=None, complete=False, period=period_obj, gaps=["unsupported_fact_type"]),
            unknowns=["fact_type is not supported"], summary="Unsupported fact type.",
        )
    allowed = _TARGET_KEYS[ft]
    unknown = set(target) - allowed
    if unknown:
        raise FactQueryError(f"unknown target fields for {ft}: {sorted(unknown)}")
    if period is not None:
        target.pop("period", None)
    target.pop("period", None)
    target.pop("as_of", None)
    if ft == ev.FACT_ASSET_TRANSFER:
        return verify_asset_transfer(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_ACCOUNT_PAYMENT:
        return verify_account_payment(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_CONTRACT_EXECUTION:
        return verify_contract_execution(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_RIGHT_VALIDITY:
        return verify_right_validity(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_RIGHT_USAGE:
        return verify_right_usage(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_STATEMENT_ISSUED:
        return verify_statement_issued(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_NEWS_PUBLICATION:
        return verify_news_publication(observer, period=period, as_of=as_of, **target)
    if ft == ev.FACT_COMPANY_REGISTRATION:
        return verify_company_registration(observer, period=period, as_of=as_of, **target)
    return verify_world_event(observer, period=period, as_of=as_of, **target)


def _subject_kind(subject: str, subject_type: str | None, observer: object) -> tuple[str, str]:
    raw = str(subject or "").strip()
    st = str(subject_type or "").strip().lower()
    if not raw and not st:
        raise FactQueryError("subject is required")
    if st in {"account", "company", "contract"}:
        return st, raw
    low = raw.lower()
    if low.startswith(("user:", "project:", "external:", "bot:", "mm:")):
        return "account", raw
    if low.startswith(("issuer:", "company:")):
        return "company", raw.split(":", 1)[1]
    if low.startswith("contract:"):
        return "contract", raw.split(":", 1)[1]
    if low.startswith("account:"):
        return "account", raw.split(":", 1)[1]
    return ("account", raw)


def investigate(
    observer: object, subject: str, *, subject_type: str | None = None,
    as_of: Any = None, period: Mapping[str, Any] | None = None, limit: int = 20,
) -> dict[str, Any]:
    """Bounded, read-only leads about an authorized subject.

    Sources: own/authorized account balance and ledger moves, positions, held /
    issued RIGHTs, readable contracts the subject is a party to, approved
    company disclosures and public news broadcasts, and named attestation
    claims when the plugin adapter is available.  No motive/guilt inference,
    no simulation and no model call is made; unauthorized account/contract
    subjects produce the same generic denial as non-existent ones.
    """
    try:
        limit = max(1, min(int(limit), ev.MAX_INVESTIGATE_LIMIT))
    except (TypeError, ValueError) as exc:
        raise FactQueryError("limit must be an integer") from exc
    as_of_dt, period_obj = _time_args(period, as_of)
    kind, ident = _subject_kind(subject, subject_type, observer)
    obs_key = ev.observer_key(observer)
    q = {
        "schema_version": ev.SCHEMA_VERSION, "fact_type": "investigation", "subject_kind": kind,
        "subject": ident.strip().lower() if kind == "account" else ident.strip(),
        "period": period_obj.as_view(), "as_of": ev.iso(as_of_dt), "observer": obs_key, "limit": limit,
    }
    base: dict[str, Any] = {
        "schema_version": ev.SCHEMA_VERSION,
        "query_id": "inv_" + ev._sha(ev.canonical_json(q)),
        "fact_type": "investigation", "subject": {"kind": kind, "id": ident.strip()},
        "period": period_obj.as_view(), "as_of": ev.iso(as_of_dt), "limit": limit,
        "status": "OK", "leads": [], "sources": [], "gaps": [], "next_queries": [],
        "unknowns": [], "explanation": {"summary": "", "inference": "none", "model_calls": 0},
    }

    def denied() -> dict[str, Any]:
        base.update({
            "status": "UNAUTHORIZED",
            "gaps": ["not_authorized"],
            "unknowns": ["requester is not authorized to investigate this subject"],
            "explanation": {"summary": "No authorized leads are available for this subject.", "inference": "none", "model_calls": 0},
        })
        return base

    if kind == "account":
        account_id = ev.normalize_account(ident)
        if not ev.account_authorized(observer, account_id):
            return denied()
        try:
            account_row = ev.fetchone("SELECT account_id, owner_type, cash, status FROM accounts WHERE account_id = ? LIMIT 1", (account_id,))
            if account_row is None:
                return denied()
            positions = ev.fetchall("SELECT symbol, quantity FROM positions WHERE account_id = ? ORDER BY symbol ASC LIMIT ?", (account_id, limit + 1))
            ledger, truncated = ev.ledger_entries_for_account(account_id, limit=max(limit * 5, 100))
            rights_rows = ev.fetchall(
                "SELECT credential_id, kind, issuer_id, holder_id, status, expires_at FROM rights "
                "WHERE holder_id = ? OR issuer_id = ? ORDER BY rowid DESC LIMIT ?",
                (account_id, account_id, limit + 1),
            )
            contracts = ev.fetchall(
                "SELECT contract_id, title, status, created_at FROM contracts WHERE lower(creator_id) = ? "
                "OR lower(parties_json) LIKE ? ORDER BY created_at DESC LIMIT ?",
                (account_id, f'%"{account_id}"%', limit * 2),
            )
        except SourceUnavailable as exc:
            base.update({"status": _UNAVAIL, "gaps": ["source_unavailable"], "unknowns": [str(exc)]})
            return base
        resolver = ev.LedgerTimeResolver()
        leads: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        gaps: list[str] = []
        if truncated:
            gaps.append("ledger_entries_truncated")
        if resolver.unresolved_events:
            gaps.append("ledger_logical_time_unresolved")
        # Ledger payments/receipts (bounded).
        for entry in reversed(ledger):
            if len(leads) >= limit:
                gaps.append("leads_truncated")
                break
            if str(entry.get("asset_type") or "").upper() != "CASH":
                continue
            delta = float(entry.get("delta") or 0.0)
            if abs(delta) <= 1e-12:
                continue
            t = ev.parse_iso(entry.get("created_at"))
            resolved, kind_ev, linked = resolver.resolve(str(entry.get("event_id") or ""))
            occurred = resolved or t
            if occurred is not None and occurred > as_of_dt:
                continue
            in_period = occurred is not None and period_obj.includes(occurred)
            if not in_period and period is not None:
                continue
            leads.append({
                "kind": "cash_payment" if delta < 0 else "cash_receipt",
                "summary": f"CASH {'outflow' if delta < 0 else 'inflow'} {round(abs(delta), 2)} recorded in the room ledger.",
                "occurred_at": ev.iso(occurred), "logical_time_resolved": resolved is not None,
                "authorization_scope": "account_owner",
                "ref": {"fact_type": ev.FACT_ACCOUNT_PAYMENT, "target": {"account_id": account_id}},
            })
            sources.append({
                "source_type": "ledger_entry", "source_id": str(entry.get("entry_id") or ""),
                "occurred_at": ev.iso(occurred), "logical_time_resolved": resolved is not None,
                "event_id": str(entry.get("event_id") or ""),
            })
        if len(leads) < limit:
            for pos in positions[: max(0, limit - len(leads))]:
                leads.append({
                    "kind": "position",
                    "summary": f"Position in {pos['symbol']} held by the account.",
                    "authorization_scope": "account_owner",
                    "ref": {"fact_type": ev.FACT_ASSET_TRANSFER, "target": {"asset_type": "EQUITY", "symbol": str(pos["symbol"]), "from_account": account_id}},
                })
        for row in rights_rows:
            if len(leads) >= limit:
                gaps.append("leads_truncated")
                break
            leads.append({
                "kind": "right",
                "summary": f"RIGHT {row['credential_id']} ({row['status']}) is registered with the subject as holder or issuer.",
                "authorization_scope": "right_holder_or_issuer",
                "ref": {"fact_type": ev.FACT_RIGHT_VALIDITY, "target": {"credential_id": str(row["credential_id"])}},
            })
        for c in contracts:
            if len(leads) >= limit:
                gaps.append("leads_truncated")
                break
            if not ev.contract_authorized(observer, str(c["contract_id"])):
                continue
            leads.append({
                "kind": "contract",
                "summary": f"Readable contract {c['contract_id']} ({c['status']}) lists the subject among its participants.",
                "authorization_scope": "contract_party",
                "ref": {"fact_type": ev.FACT_CONTRACT_EXECUTION, "target": {"contract_id": str(c["contract_id"])}},
            })
        # Company/public traces if the account name maps to a listed symbol.
        symbol = account_id.split(":", 1)[1].upper() if account_id.startswith("user:") else ""
        if symbol and len(leads) < limit:
            try:
                hist = ev.company_history(symbol)
            except SourceUnavailable:
                hist = []
            if hist:
                base["next_queries"].append({"fact_type": ev.FACT_COMPANY_REGISTRATION, "target": {"symbol": symbol, "basis": "auto"}})
        base["next_queries"].extend([
            {"fact_type": ev.FACT_ACCOUNT_PAYMENT, "target": {"account_id": account_id}},
            {"fact_type": ev.FACT_ASSET_TRANSFER, "target": {"asset_type": "CASH", "symbol": "CASH", "from_account": account_id}},
        ])
        base["leads"] = leads[:limit]
        base["sources"] = sources[: limit * 2]
        base["gaps"] = gaps
        base["unknowns"] = list(gaps)
        base["explanation"]["summary"] = (
            "Authorized account traces only: ledger moves, positions, rights and readable contracts. "
            "No inference about intent, guilt or undisclosed facts is made."
        )
        return base

    if kind == "contract":
        cid = ident.strip()
        try:
            row, events, truncated, event_error = _contract_context(cid)
        except SourceUnavailable:
            return denied()
        if row is None and not events:
            return denied()
        readable = bool(row is not None and ev.contract_authorized(observer, cid, row=row)) or bool(
            row is None and events and ev.contract_authorized(observer, cid, events=events)
        )
        if not readable:
            return denied()
        if event_error is not None or events is None:
            base.update({"status": _UNAVAIL, "gaps": ["contract_events_unavailable"]})
            return base
        status_at, runs_at, _ = _contract_state_at(row, events, as_of_dt)
        settlements = _collect_settlements(events, as_of_dt)
        leads = [{
            "kind": "contract_status",
            "summary": f"Contract status at as_of is {status_at}; {len(settlements)} settlement id(s) appear in readable events.",
            "authorization_scope": "contract_party",
            "ref": {"fact_type": ev.FACT_CONTRACT_EXECUTION, "target": {"contract_id": cid}},
        }]
        for sid, g in list(settlements.items())[: max(0, limit - 1)]:
            leads.append({
                "kind": "contract_settlement",
                "summary": "A settlement event was recorded for this contract; verify actual ledger backing separately.",
                "occurred_at": ev.iso(g["occurred_at"]),
                "authorization_scope": "contract_party",
                "ref": {"fact_type": ev.FACT_CONTRACT_EXECUTION, "target": {"contract_id": cid}},
            })
        if truncated:
            base["gaps"].append("contract_events_truncated")
        base["leads"] = leads[:limit]
        base["next_queries"] = [{"fact_type": ev.FACT_CONTRACT_EXECUTION, "target": {"contract_id": cid}}]
        base["explanation"]["summary"] = "Readable contract events only; raw private account readings, drafts and unrelated contracts are excluded."
        base["unknowns"] = list(base["gaps"])
        return base

    # Company / issuer subject: public disclosures and public news broadcasts.
    symbol = ident.strip().upper()
    try:
        public_rows_raw, public_gaps = _public_disclosures(symbol, as_of_dt)
    except SourceUnavailable:
        public_rows_raw, public_gaps = [], ["company_disclosures_unavailable"]
    leads = []
    sources = []
    for p in public_rows_raw[-limit:]:
        in_period = period_obj.includes(p["_occurred_dt"])
        if period is not None and not in_period:
            continue
        leads.append({
            "kind": "company_disclosure",
            "summary": f"Approved public disclosure records state {p['state']} (disclosed {p['disclosed_at']}); news publication: {bool(p['published_in_news'])}.",
            "occurred_at": p["occurred_at"], "disclosed_at": p["disclosed_at"],
            "authorization_scope": "public",
            "ref": {"fact_type": ev.FACT_COMPANY_REGISTRATION, "target": {"symbol": symbol, "basis": "public"}},
        })
        sources.append({"source_type": "company_disclosure", "source_id": p["disclosure_id"], "disclosed_at": p["disclosed_at"], "published_in_news": p["published_in_news"]})
    # Public news cards tagged with the symbol (bounded); emit one lead per card.
    try:
        news_cards = ev.fetchall(
            "SELECT card_id, kind, published_at FROM news WHERE variant_id IS NULL "
            "AND symbols_json LIKE ? ORDER BY COALESCE(published_at, created_at) DESC LIMIT ?",
            (f'%"{symbol}"%', limit),
        )
        for card in news_cards:
            if len(leads) >= limit:
                break
            vars_, _ = ev.news_variants(str(card["card_id"]))
            public_any = False
            for v in vars_:
                try:
                    if ev.broadcasts_for_variant(str(v["variant_id"]), as_of=as_of_dt):
                        public_any = True
                        break
                except SourceUnavailable:
                    break
            if not public_any:
                continue
            leads.append({
                "kind": "public_news",
                "summary": "A publicly broadcast news card mentions this subject; broadcast is not proof of the underlying fact.",
                "published_at": card["published_at"],
                "authorization_scope": "public",
                "ref": {"fact_type": ev.FACT_NEWS_PUBLICATION, "target": {"card_id": str(card["card_id"])}},
            })
            sources.append({"source_type": "news_card", "source_id": str(card["card_id"]), "published_at": card["published_at"]})
    except SourceUnavailable:
        public_gaps.append("news_unavailable")
    # Named statements via optional plugin; absence never blocks the rest.
    try:
        raw = ev.run_adapter(ev.FACT_STATEMENT_ISSUED, {
            "observer": ev.observer_key(observer), "principal": f"issuer:{symbol}",
            "claim_id": None, "case_id": None, "via_contract_id": None,
            "as_of": as_of_dt, "period": period_obj, "internal": ev.is_internal_observer(observer),
        })
        for claim in list(raw.get("claims") or [])[: max(0, limit - len(leads))]:
            if not isinstance(claim, Mapping):
                continue
            leads.append({
                "kind": "named_statement",
                "summary": f"Readable signed statement {claim.get('claim_id')} ({claim.get('statement_kind')}, {claim.get('conclusion')}).",
                "issued_at": str(claim.get("issued_at") or ""),
                "authorization_scope": "attestation_readers",
                "ref": {"fact_type": ev.FACT_STATEMENT_ISSUED, "target": {"claim_id": str(claim.get("claim_id")), "principal": claim.get("issuer_id")}},
            })
            sources.append({"source_type": "attestation_claim", "source_id": str(claim.get("claim_id")), "version": claim.get("version")})
    except AdapterNotAvailable:
        public_gaps.append("statement_adapter_unavailable")
    base["leads"] = leads[:limit]
    base["sources"] = sources[: limit * 2]
    base["gaps"] = list(dict.fromkeys(public_gaps + (["leads_truncated"] if len(leads) > limit else [])))
    base["unknowns"] = list(base["gaps"])
    base["next_queries"] = [
        {"fact_type": ev.FACT_COMPANY_REGISTRATION, "target": {"symbol": symbol, "basis": "public"}},
        {"fact_type": ev.FACT_WORLD_EVENT, "target": {"fact_key": ""}, "note": "supply a world fact key when known"},
    ]
    base["explanation"]["summary"] = (
        "Public company disclosures and publicly broadcast news only; internal registration, undisclosed facts and "
        "candidate branches are not exposed to public investigation. No motive or guilt inference is made."
    )
    return base


trace_subject = investigate


__all__ = [
    "FactQueryError",
    "verify_fact",
    "verify_asset_transfer",
    "verify_account_payment",
    "verify_contract_execution",
    "verify_right_validity",
    "verify_right_usage",
    "verify_statement_issued",
    "verify_news_publication",
    "verify_company_registration",
    "verify_world_event",
    "investigate",
    "trace_subject",
]
