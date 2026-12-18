"""Restricted, read-only contract references to issued attestation statements.

Design 18 E01 §5: a contract fixes the accepted certification source, the
proposition, the protocol version, the subject/object, the observation window
and whether future corrections are accepted.  The execution layer may only
read *committed structured results* for that case/period/protocol; it must not
call an adapter, start an investigation, append an event or write any fact.

This module is the prototype's read-only bridge for that rule.  It does not
modify the contract DSL or ``services/contracts.py``; contract terms simply
carry a list under ``attestation_bindings``::

    {
      "attestation_bindings": [
        {
          "case_id": "<case uuid>",
          "claim_id": "<optional pinned statement id>",
          "period_index": 0,                  # optional (periodic reports)
          "observation_start": "2026-...Z",   # pinned / matched half-open window
          "observation_end": "2026-...Z",
          "protocol_version": "attest-v1",
          "accept_corrections": false,        # true -> follow correction chain as of evaluation
          "accepted_conclusions": ["FOUND"]   # optional whitelist; empty/omitted = any
        }
      ]
    }

Public entry points (all pure reads; no adapter calls, no events, no writes):

* ``normalize_binding`` / ``binding_digest`` - canonical binding validation;
* ``binding_candidates`` / ``candidate_binding`` - what a contract may bind to
  at a point in time (observer-scoped);
* ``resolve_binding`` - resolve one binding at ``as_of`` (trusted internal path
  when ``observer_id=None``; otherwise the observer must be a case reader, a
  contract party whose terms contain the binding, or a public reader of an
  explicitly disclosed statement);
* ``resolve_contract_reference`` - verify the binding is actually listed in the
  contract's terms and the observer may read the contract, then resolve;
* ``contract_party_may_read_claim`` - bridge used by case/claim reads so a
  contract party can read the statement it relies on (never the working
  papers).

Semantics:

* a claim is invisible before ``issued_at`` (``NOT_YET_ISSUED``; no conclusion
  or claim id leaks);
* with ``accept_corrections=False`` the pinned/root version remains the
  contract's version even after a correction (``validity_status=SUPERSEDED``);
* with ``accept_corrections=True`` and an ``as_of`` after the correction, the
  latest correction issued by ``as_of`` is used; the same as_of before the
  correction still resolves the old version (old view sees old);
* ``accepted`` additionally requires the conclusion to be in
  ``accepted_conclusions`` (if given), the statement kind whitelist (if given),
  and the statement not to be WITHDRAWN/EXPIRED;
* no raw material content or working-paper ids are ever returned; only the
  public-safe basis and the correction chain summary;
* authorised/unauthorised/missing targets that the observer may not see yield
  the same generic ``NOT_ACCESSIBLE`` result (or ``AttestationNotFoundError``
  for case enumeration helpers), never a distinguishable existence signal.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite import attestations as store
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.services import attestation_registry as reg
from ifrontier.services.explanations.access import contract_readable_by

__all__ = [
    "BINDING_TERMS_KEY",
    "normalize_binding",
    "binding_digest",
    "extract_contract_bindings",
    "binding_accepts_claim",
    "binding_candidates",
    "candidate_binding",
    "resolve_binding",
    "resolve_contract_reference",
    "contract_party_may_read_claim",
    "attestation_cycle_failed",
    "binding_dependency_deferred",
]

BINDING_TERMS_KEY = "attestation_bindings"
_TERMS_BINDING_KEYS = ("attestation_bindings", "attestation_refs", "certification_bindings")
_SUPPORTED_CONCLUSIONS = set(reg.CONCLUSIONS)

# Synthetic failure markers are stored in ``attestation_decisions`` under this
# reserved prefix (see ``attestation_service_schedule``).  Adapter decisions
# are FAILED/PENDING on their own rows; normal READY/COMMITTED results never
# count as failures.  Only rows listed here make a bound rule defer.
_FAILURE_KEY_PREFIX = "failure:"
_CYCLE_FAILURE_KEY = "failure:cycle"
_ACTIVE_FAILURE_STATUSES = {"FAILED", "PENDING"}
_FAILURE_REASONS = {
    "report": "report_failure_pending",
    "exception": "exception_failure_pending",
    "review": "review_failure_pending",
    "case_tick": "case_tick_failure_pending",
    "cycle": "attestation_cycle_failed",
}


# ---------------------------------------------------------------------------
# Binding normalisation
# ---------------------------------------------------------------------------


def _norm_time(value: object, *, name: str) -> str:
    return reg._iso(reg._parse_dt(value, name=name))


def normalize_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and canonicalise one contract binding specification.

    Raises :class:`AttestationValidationError` on malformed inputs.  Missing
    optional fields become explicit defaults so two equivalent bindings compare
    equal and digests are stable.
    """
    if not isinstance(binding, Mapping):
        raise reg.AttestationValidationError("attestation binding must be an object")
    case_id = str(binding.get("case_id") or "").strip()
    if not case_id:
        raise reg.AttestationValidationError("binding.case_id is required")
    protocol_version = str(binding.get("protocol_version") or "").strip()
    if not protocol_version:
        raise reg.AttestationValidationError("binding.protocol_version is required")
    claim_id = str(binding.get("claim_id") or "").strip() or None
    period_index = binding.get("period_index")
    if period_index is not None:
        try:
            period_index = int(period_index)
        except (TypeError, ValueError) as exc:
            raise reg.AttestationValidationError("binding.period_index must be an integer") from exc
        if period_index < 0:
            raise reg.AttestationValidationError("binding.period_index must be >= 0")
    start_raw = binding.get("observation_start")
    end_raw = binding.get("observation_end")
    observation_start = _norm_time(start_raw, name="binding.observation_start") if start_raw else None
    observation_end = _norm_time(end_raw, name="binding.observation_end") if end_raw else None
    if (observation_start is None) != (observation_end is None):
        raise reg.AttestationValidationError("binding observation_start and observation_end must be supplied together")
    if observation_start is not None and observation_end is not None:
        if reg._parse_dt(observation_end) <= reg._parse_dt(observation_start):
            raise reg.AttestationValidationError("binding observation_end must be after observation_start")
    if claim_id is None and observation_start is None and period_index is None:
        raise reg.AttestationValidationError(
            "binding requires claim_id, observation_start/observation_end or period_index"
        )
    accepted_conclusions = []
    for item in binding.get("accepted_conclusions") or []:
        text = str(item or "").strip().upper()
        if not text:
            continue
        if text not in _SUPPORTED_CONCLUSIONS:
            raise reg.AttestationValidationError(f"binding.accepted_conclusions contains unknown conclusion {text!r}")
        if text not in accepted_conclusions:
            accepted_conclusions.append(text)
    accepted_conclusions.sort()
    accepted_kinds = []
    for item in binding.get("accepted_statement_kinds") or []:
        text = str(item or "").strip().upper()
        if not text:
            continue
        if text not in reg.STATEMENT_KINDS:
            raise reg.AttestationValidationError(f"binding.accepted_statement_kinds contains unknown kind {text!r}")
        if text not in accepted_kinds:
            accepted_kinds.append(text)
    accepted_kinds.sort()
    return {
        "case_id": case_id,
        "claim_id": claim_id,
        "period_index": period_index,
        "observation_start": observation_start,
        "observation_end": observation_end,
        "protocol_version": protocol_version,
        "accept_corrections": reg._bool_value(binding.get("accept_corrections"), default=False),
        "accepted_conclusions": accepted_conclusions,
        "accepted_statement_kinds": accepted_kinds,
    }


def binding_digest(binding: Mapping[str, Any]) -> str:
    """Stable digest of a canonical binding."""
    return reg._digest(normalize_binding(binding))


def _bindings_equivalent(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return normalize_binding(a) == normalize_binding(b)


def extract_contract_bindings(terms: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return canonical bindings declared in contract/signing terms.

    Accepts ``terms["attestation_bindings"]`` (preferred), plus the aliases
    ``attestation_refs`` / ``certification_bindings`` and a nested
    ``terms["attestation"]["bindings"]``.  Malformed entries are skipped here;
    signing-time validation should use :func:`normalize_binding` directly so a
    malformed binding fails loudly.  Pure read; no database access.
    """
    if not isinstance(terms, Mapping):
        return []
    raw: Any = None
    for key in _TERMS_BINDING_KEYS:
        if key in terms and terms.get(key) is not None:
            raw = terms.get(key)
            break
    if raw is None and isinstance(terms.get("attestation"), Mapping):
        raw = terms["attestation"].get("bindings")
    if raw is None:
        return []
    items: Sequence[Any]
    if isinstance(raw, Mapping):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        try:
            out.append(normalize_binding(item))
        except reg.AttestationError:
            continue
    return out


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _contract_row(contract_id: object) -> Any:
    try:
        return get_contract_record(str(contract_id or ""))
    except Exception:
        return None


def _contract_terms(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    raw = getattr(row, "terms_json", None)
    if raw is None and isinstance(row, Mapping):
        raw = row.get("terms_json")
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _all_claims(case_id: str) -> list[dict[str, Any]]:
    rows = store.list_rows(
        store.TABLE_CLAIMS,
        where="case_id = ?",
        params=(case_id,),
        order_by="issued_at ASC, version ASC, claim_id ASC",
    )
    return [reg._decode(row, reg._CLAIM_JSON) for row in rows]


def _claim_in_binding_chain(claim: Mapping[str, Any], binding: Mapping[str, Any]) -> bool:
    """Structural membership: is ``claim`` in the chain/window this binding names?"""
    if str(claim.get("case_id")) != binding.get("case_id"):
        return False
    if str(claim.get("protocol_version")) != binding.get("protocol_version"):
        return False
    if binding.get("claim_id"):
        pinned = reg._load_claim(binding["claim_id"])
        chain_root = pinned["root_claim_id"] if pinned is not None else binding["claim_id"]
        if claim["claim_id"] != binding["claim_id"] and claim.get("root_claim_id") != chain_root:
            return False
    if binding.get("period_index") is not None and claim.get("period_index") != binding.get("period_index"):
        return False
    if binding.get("observation_start") and binding.get("observation_end"):
        if claim.get("observation_start") != binding["observation_start"] or claim.get("observation_end") != binding["observation_end"]:
            return False
    return True


def binding_accepts_claim(binding: Mapping[str, Any], claim: Mapping[str, Any]) -> bool:
    """Whether ``claim`` structurally matches the binding (ignoring as_of/validity)."""
    b = normalize_binding(binding)
    if not _claim_in_binding_chain(claim, b):
        return False
    if b["accepted_statement_kinds"] and str(claim.get("statement_kind")) not in b["accepted_statement_kinds"]:
        return False
    return True


def _root_candidates(case_id: str, binding: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if binding.get("claim_id"):
        pinned = next((c for c in claims if c["claim_id"] == binding["claim_id"]), None)
        if pinned is not None and _claim_in_binding_chain(pinned, binding):
            return [pinned]
        return []
    roots = [
        c
        for c in claims
        if c["root_claim_id"] == c["claim_id"]
        and _claim_in_binding_chain(c, binding)
        and str(c.get("statement_kind")) != reg.KIND_CORRECTION
    ]
    return roots


def _follow_corrections(
    claim: Mapping[str, Any], *, accept_corrections: bool, as_of: datetime
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return ``(effective_claim, chain)`` following corrections issued by as_of."""
    chain: list[dict[str, Any]] = []
    current = dict(claim)
    seen: set[str] = set()
    while True:
        chain.append(current)
        if not accept_corrections:
            break
        successor_id = current.get("superseded_by_claim_id")
        if not successor_id or successor_id in seen:
            break
        seen.add(successor_id)
        successor = reg._load_claim(successor_id)
        if successor is None:
            break
        issued = reg._parse_dt(successor.get("issued_at"), name="issued_at")
        if issued > as_of:
            break
        current = successor
    return current, chain


def _chain_summary(chain: Sequence[Mapping[str, Any]], as_of: datetime) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for claim in chain:
        out.append(
            {
                "claim_id": claim["claim_id"],
                "version": int(claim.get("version") or 1),
                "statement_kind": claim.get("statement_kind"),
                "conclusion": claim.get("conclusion"),
                "issued_at": claim.get("issued_at"),
                "superseded_at": claim.get("superseded_at"),
                "validity_status": reg.claim_as_of_status(claim, as_of),
            }
        )
    return out


def _generic_denied(*, reason: str = reg.GENERIC_NOT_FOUND) -> dict[str, Any]:
    return {
        "resolved": False,
        "accepted": False,
        "readable": False,
        "status": "NOT_ACCESSIBLE",
        "generic": True,
        "reason": reason,
        "binding": None,
        "claim_id": None,
        "conclusion": None,
    }


def _not_resolved(status: str, binding: Mapping[str, Any], *, accepted: bool = False) -> dict[str, Any]:
    return {
        "resolved": False,
        "accepted": accepted,
        "readable": False,
        "status": status,
        "generic": False,
        "reason": status,
        "binding": dict(binding),
        "claim_id": None,
        "conclusion": None,
    }


def _contract_authorization(
    observer: object, contract_id: object, binding: Mapping[str, Any]
) -> tuple[bool, str]:
    """Whether observer may read this contract and the binding is in its terms."""
    row = _contract_row(contract_id)
    if row is None:
        return False, "contract not found"
    if not contract_readable_by(observer, contract_id, row=row):
        return False, "contract not readable"
    bindings = extract_contract_bindings(_contract_terms(row))
    if not any(_bindings_equivalent(item, binding) for item in bindings):
        return False, "binding is not part of the contract terms"
    return True, ""


def contract_party_may_read_claim(
    observer: object, contract_id: object, claim: Mapping[str, Any], *, as_of: object | None = None
) -> bool:
    """Bridge for statement reads: a contract party may read its bound chain.

    Never grants access to working papers; only the statement projection.
    Returns False for unreadable contracts or bindings not listed in the terms.
    """
    row = _contract_row(contract_id)
    if row is None:
        return False
    if not contract_readable_by(observer, contract_id, row=row):
        return False
    terms = _contract_terms(row)
    bindings = extract_contract_bindings(terms)
    when = reg._now(as_of) if as_of is not None else reg._now()
    for binding in bindings:
        if not _claim_in_binding_chain(claim, binding):
            continue
        if binding["accepted_statement_kinds"] and str(claim.get("statement_kind")) not in binding["accepted_statement_kinds"]:
            # A party may still read the referenced chain; the whitelist only
            # decides whether the binding accepts the conclusion.
            pass
        issued = reg._parse_dt(claim.get("issued_at"), name="issued_at")
        if issued <= when:
            return True
    return False


# ---------------------------------------------------------------------------
# Binding candidates
# ---------------------------------------------------------------------------


def candidate_binding(claim_id: str, *, accept_corrections: bool = False) -> dict[str, Any]:
    """Suggest a pinned binding spec for one statement."""
    store.ensure_schema(readonly=True)
    claim = reg._load_claim(claim_id)
    if claim is None:
        reg._deny()
    spec: dict[str, Any] = {
        "case_id": claim["case_id"],
        "claim_id": claim["claim_id"],
        "observation_start": claim["observation_start"],
        "observation_end": claim["observation_end"],
        "protocol_version": claim["protocol_version"],
        "accept_corrections": bool(accept_corrections),
    }
    if claim.get("period_index") is not None:
        spec["period_index"] = claim["period_index"]
    return normalize_binding(spec)


def binding_candidates(
    case_id: str, *, as_of: object | None = None, observer_id: str | None = None
) -> dict[str, Any]:
    """List what a contract may bind to for ``case_id`` at ``as_of``.

    Only case readers (or the trusted internal path ``observer_id=None``) may
    enumerate candidates; others get the generic denial.  Candidates are the
    latest issued statement of each root chain as of the view time, including
    their as-of validity status.  The suggested ``binding`` is pinned to that
    statement with ``accept_corrections=False``.
    """
    store.ensure_schema(readonly=True)
    case = reg._load_case(case_id)
    if case is None:
        reg._deny()
    service = reg._load_service(case["service_id"])
    reviewer = reg._load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
    if not reg._case_is_readable(observer_id, case, service=service, reviewer=reviewer):
        reg._deny()
    when = reg._now(as_of) if as_of is not None else reg._now()
    when_iso = reg._iso(when)
    claims = [c for c in _all_claims(case_id) if reg._parse_dt(c["issued_at"], name="issued_at") <= when]
    tips: dict[str, dict[str, Any]] = {}
    for claim in claims:
        root = claim["root_claim_id"]
        current = tips.get(root)
        if current is None or (
            reg._parse_dt(current["issued_at"]) <= reg._parse_dt(claim["issued_at"])
            and int(claim.get("version") or 1) >= int(current.get("version") or 1)
        ):
            tips[root] = claim
    candidates: list[dict[str, Any]] = []
    for root_id, tip in sorted(tips.items(), key=lambda item: (reg._parse_dt(item[1]["issued_at"]), item[0])):
        pub = reg.public_claim_view(tip, when_iso)
        candidates.append(
            {
                "claim_id": tip["claim_id"],
                "root_claim_id": root_id,
                "statement_kind": tip.get("statement_kind"),
                "period_index": tip.get("period_index"),
                "conclusion": tip.get("conclusion"),
                "version": int(tip.get("version") or 1),
                "issued_at": tip.get("issued_at"),
                "validity_status": pub["validity_status"],
                "investigated": bool(tip.get("investigated")),
                "observation_start": tip.get("observation_start"),
                "observation_end": tip.get("observation_end"),
                "protocol_version": tip.get("protocol_version"),
                "binding": candidate_binding(tip["claim_id"], accept_corrections=False),
            }
        )
    return {"case_id": case_id, "as_of": when_iso, "candidates": candidates}


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _authorize_read(
    observer_id: str | None,
    binding: Mapping[str, Any],
    *,
    contract_id: str | None,
    as_of: datetime,
) -> tuple[str, bool, str]:
    """Return ``(mode, allowed, reason)``: mode is internal/case/contract/public."""
    if observer_id is None:
        return "internal", True, ""
    if contract_id:
        ok, why = _contract_authorization(observer_id, contract_id, binding)
        if not ok:
            return "contract", False, why
        return "contract", True, ""
    case = reg._load_case(binding["case_id"])
    if case is not None:
        service = reg._load_service(case["service_id"])
        reviewer = reg._load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if reg._case_is_readable(observer_id, case, service=service, reviewer=reviewer):
            return "case", True, ""
    # Otherwise only explicitly disclosed public statements may be resolved.
    return "public", True, ""


def _public_readable(claim: Mapping[str, Any], observer_id: str, as_of: datetime) -> bool:
    if observer_id is None:
        return True
    if str(claim.get("visibility") or "").upper() != "PUBLIC":
        return False
    disclosed = claim.get("disclosed_at")
    if not disclosed:
        return False
    return reg._parse_dt(disclosed, name="disclosed_at") <= as_of


# ---------------------------------------------------------------------------
# Computation-failure dependency detection (read-only; no writes/adapter calls)
# ---------------------------------------------------------------------------


def _decision_failure_rows(case_id: str) -> list[dict[str, Any]]:
    """FAILED/PENDING decision rows for one case plus the global cycle marker."""

    return store.list_rows(
        store.TABLE_DECISIONS,
        where="case_id IN (?, '*') AND status IN ('FAILED', 'PENDING')",
        params=(str(case_id),),
        order_by="updated_at ASC, rowid ASC",
    )


def _claim_issued(claim: Mapping[str, Any], when: datetime) -> bool:
    try:
        return reg._parse_dt(claim.get("issued_at"), name="issued_at") <= when
    except (TypeError, ValueError):
        return False


def _root_claim_exists(claims: Sequence[Mapping[str, Any]], when: datetime, *, period_index: int | None = None) -> bool:
    """Whether an already-issued *root* statement exists (as of ``when``).

    A root claim is the original statement of a chain; once it is committed,
    an earlier adapter FAILED/PENDING attempt for that period/case has been
    resolved (either by a later retry or by a procedural NO_REPORT/INCOMPLETE
    record) and must no longer defer contracts.
    """

    for claim in claims:
        if claim.get("root_claim_id") != claim.get("claim_id"):
            continue
        if period_index is not None and claim.get("period_index") != period_index:
            continue
        if _claim_issued(claim, when):
            return True
    return False


def _challenge_target_period(challenge: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]) -> int | None:
    claim_id = str(challenge.get("claim_id") or "").strip()
    if not claim_id:
        return None
    for claim in claims:
        if str(claim.get("claim_id")) == claim_id:
            period = claim.get("period_index")
            return int(period) if period is not None else None
    claim = reg._load_claim(claim_id)
    if claim is not None and claim.get("period_index") is not None:
        return int(claim["period_index"])
    return None


def _failure_scope(
    row: Mapping[str, Any], claims: Sequence[Mapping[str, Any]], when: datetime
) -> dict[str, Any] | None:
    """Classify one failure row; ``None`` means resolved/superseded/inactive."""

    key = str(row.get("decision_key") or "")
    dtype = str(row.get("decision_type") or "").upper()
    if key == _CYCLE_FAILURE_KEY:
        return {"kind": "cycle"}
    if key.startswith(_FAILURE_KEY_PREFIX):
        if key.endswith(":tick"):
            return {"kind": "case_tick"}
        if ":challenge:" in key:
            tail = key.split(":challenge:", 1)[1]
            challenge_id, _, stage = tail.rpartition(":")
            if not challenge_id or not stage:
                return {"kind": "case_tick"}
            challenge = reg._load_challenge(challenge_id)
            if challenge is None:
                return None
            if stage == "review":
                if str(challenge.get("status")) not in reg._CHALLENGE_LIVE_STATES:
                    return None
            else:  # finalize
                if bool(challenge.get("final")) or bool(
                    (challenge.get("ruling_detail") or {}).get("finance_settled")
                ):
                    return None
                if str(challenge.get("status")) not in reg.CHALLENGE_RULINGS:
                    return None
            return {
                "kind": "review",
                "period_index": _challenge_target_period(challenge, claims),
                "challenge_id": challenge_id,
            }
        return {"kind": "case_tick"}
    if dtype == "REPORT":
        period = row.get("period_index")
        if period is not None and _root_claim_exists(
            claims, when, period_index=int(period)
        ):
            return None
        return {
            "kind": "report",
            "period_index": int(period) if period is not None else None,
        }
    if dtype == "EXCEPTION":
        if _root_claim_exists(claims, when):
            return None
        return {"kind": "exception", "period_index": None}
    if dtype == "REVIEW":
        challenge_id = key[len("review:") :] if key.startswith("review:") else ""
        challenge = reg._load_challenge(challenge_id) if challenge_id else None
        if challenge is None or str(challenge.get("status")) not in reg._CHALLENGE_LIVE_STATES:
            return None
        period = row.get("period_index")
        if period is None:
            period = _challenge_target_period(challenge, claims)
        return {
            "kind": "review",
            "period_index": int(period) if period is not None else None,
            "challenge_id": challenge_id,
        }
    return None


def _binding_target_state(
    binding: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
    when: datetime,
) -> tuple[bool, int | None]:
    """Return ``(fixed_historical, target_period)`` for one binding.

    ``fixed_historical`` means the binding resolves an already-issued version
    that does not follow later corrections (pinned claim with
    ``accept_corrections=False``; or unpinned root claim with
    ``accept_corrections=False``).  Such results are not waiting for this
    cycle's failed computation and keep their existing semantics.
    """

    case_id = str(binding["case_id"])
    claim_id = str(binding.get("claim_id") or "").strip()
    if claim_id:
        claim = reg._load_claim(claim_id)
        if claim is not None and str(claim.get("case_id")) == case_id:
            period = claim.get("period_index")
            target_period = int(period) if period is not None else None
            fixed = bool(
                _claim_issued(claim, when)
                and not binding["accept_corrections"]
                and _claim_in_binding_chain(claim, binding)
            )
            return fixed, target_period
        return False, None
    candidates = _root_candidates(case_id, binding, claims)
    issued_roots = [claim for claim in candidates if _claim_issued(claim, when)]
    if issued_roots:
        selected = sorted(
            issued_roots,
            key=lambda c: (
                reg._parse_dt(c["issued_at"], name="issued_at"),
                int(c.get("version") or 1),
                str(c["claim_id"]),
            ),
        )[-1]
        period = selected.get("period_index")
        return (not bool(binding["accept_corrections"])), (
            int(period) if period is not None else None
        )
    period_raw = binding.get("period_index")
    return False, (int(period_raw) if period_raw is not None else None)


def _period_window(
    case: Mapping[str, Any] | None, period_index: int
) -> tuple[str, str] | None:
    if case is None:
        return None
    interval = int(case.get("report_interval_seconds") or 0)
    if interval <= 0:
        return None
    try:
        obs_start = reg._parse_dt(case["observation_start"], name="observation_start")
        obs_end = reg._parse_dt(case["observation_end"], name="observation_end")
    except (KeyError, TypeError, ValueError):
        return None
    p_start = obs_start + timedelta(seconds=float(period_index * interval))
    p_end = min(
        obs_start + timedelta(seconds=float((period_index + 1) * interval)), obs_end
    )
    return reg._iso(p_start), reg._iso(p_end)


def _binding_matches_period(
    binding: Mapping[str, Any],
    failure_period: int,
    case: Mapping[str, Any] | None,
    target_period: int | None,
) -> bool:
    if target_period is not None:
        return int(target_period) == int(failure_period)
    if binding.get("period_index") is not None:
        return int(binding["period_index"]) == int(failure_period)
    start = binding.get("observation_start")
    end = binding.get("observation_end")
    if start and end:
        window = _period_window(case, int(failure_period))
        if window is not None:
            return window == (str(start), str(end))
    return True  # unknown target -> conservative deferral


def _deferred_result(kind: str, period_index: int | None) -> dict[str, Any]:
    return {
        "deferred": True,
        "reason": _FAILURE_REASONS.get(kind, "attestation_computation_pending"),
        "failure_kind": kind,
        "period_index": period_index,
        "case_id": None,
    }


def attestation_cycle_failed() -> bool:
    """Whether a whole-tick failure marker is currently active (read-only)."""

    store.ensure_schema(readonly=True)
    row = store.get_row(store.TABLE_DECISIONS, "decision_key", _CYCLE_FAILURE_KEY)
    return row is not None and str(row.get("status")) in _ACTIVE_FAILURE_STATUSES


def binding_dependency_deferred(
    binding: Mapping[str, Any],
    *,
    as_of: object | None = None,
    contract_id: str | None = None,
) -> dict[str, Any]:
    """Whether ``binding`` must defer because this cycle's result is unknown.

    Pure read-only check over persistent markers; no writes, no adapter calls
    and no events.  Returns ``{"deferred": bool, "reason": ..., "failure_kind":
    ..., "period_index": ..., "case_id": ...}``.  Ordinary READY/COMMITTED
    results, missing reports and DEFAULT_PASS never defer.  A whole-cycle
    failure marker defers every attestation reference conservatively; local
    failures only defer bindings whose bound case/period/claim/version is
    actually affected, while fixed historical versions keep evaluating.
    """

    store.ensure_schema(readonly=True)
    normalized = normalize_binding(binding)
    when = reg._now(as_of) if as_of is not None else reg._now()
    case_id = str(normalized["case_id"])
    rows = _decision_failure_rows(case_id)
    if not rows:
        return {
            "deferred": False,
            "reason": None,
            "failure_kind": None,
            "period_index": None,
            "case_id": case_id,
        }
    if any(str(row.get("decision_key") or "") == _CYCLE_FAILURE_KEY for row in rows):
        return {
            "deferred": True,
            "reason": _FAILURE_REASONS["cycle"],
            "failure_kind": "cycle",
            "period_index": None,
            "case_id": case_id,
        }
    claims = _all_claims(case_id)
    case = reg._load_case(case_id)
    fixed, target_period = _binding_target_state(normalized, claims, when)
    if fixed:
        # A pinned/root already-issued version that does not follow corrections
        # is not waiting for this cycle's failed computation.
        return {
            "deferred": False,
            "reason": None,
            "failure_kind": None,
            "period_index": target_period,
            "case_id": case_id,
        }
    for row in rows:
        scope = _failure_scope(row, claims, when)
        if scope is None:
            continue
        kind = str(scope.get("kind") or "")
        if kind in {"case_tick", "exception"}:
            result = _deferred_result(kind, scope.get("period_index"))
            result["case_id"] = case_id
            return result
        if kind == "report":
            failure_period = scope.get("period_index")
            if failure_period is None:
                result = _deferred_result(kind, None)
                result["case_id"] = case_id
                return result
            if _binding_matches_period(
                normalized, int(failure_period), case, target_period
            ):
                result = _deferred_result(kind, int(failure_period))
                result["case_id"] = case_id
                return result
            continue
        if kind == "review":
            failure_period = scope.get("period_index")
            if failure_period is not None:
                binding_period = (
                    target_period
                    if target_period is not None
                    else normalized.get("period_index")
                )
                if binding_period is not None and int(binding_period) != int(
                    failure_period
                ):
                    continue
            result = _deferred_result(kind, failure_period)
            result["case_id"] = case_id
            return result
    return {
        "deferred": False,
        "reason": None,
        "failure_kind": None,
        "period_index": target_period,
        "case_id": case_id,
    }


def resolve_binding(
    binding: Mapping[str, Any],
    *,
    as_of: object | None = None,
    observer_id: str | None = None,
    contract_id: str | None = None,
) -> dict[str, Any]:
    """Resolve one binding as of ``as_of`` without side effects.

    ``observer_id=None`` is the trusted execution path.  Otherwise the observer
    must be:
    * a case reader (client, subject, service, reviewer, authorised reader);
    * a party to ``contract_id`` whose terms list this exact binding; or
    * a reader of an explicitly disclosed PUBLIC statement.

    The result never includes working-paper ids/content.  Missing/unauthorised
    targets yield ``status="NOT_ACCESSIBLE", generic=True`` with no existence
    signal.  Before ``issued_at`` the result is ``NOT_YET_ISSUED`` (no
    conclusion or claim id).  This function never calls an adapter, appends an
    event or writes an economic fact.
    """
    store.ensure_schema(readonly=True)
    b = normalize_binding(binding)
    when = reg._now(as_of) if as_of is not None else reg._now()
    when_iso = reg._iso(when)
    mode, allowed, why = _authorize_read(observer_id, b, contract_id=contract_id, as_of=when)
    if not allowed:
        return _generic_denied()
    case = reg._load_case(b["case_id"])
    if case is None:
        if mode == "internal":
            return _not_resolved("NOT_FOUND", b)
        if mode == "contract":
            return _not_resolved("NOT_FOUND", b)
        return _generic_denied()
    claims = _all_claims(b["case_id"])
    roots = _root_candidates(b["case_id"], b, claims)
    if not roots:
        if mode in {"internal", "contract"}:
            return _not_resolved("NOT_FOUND", b)
        return _generic_denied() if mode == "public" else _not_resolved("NOT_FOUND", b)
    issued_roots = [c for c in roots if reg._parse_dt(c["issued_at"], name="issued_at") <= when]
    if not issued_roots:
        # A statement exists but is not yet committed/visible at this time.
        return _not_resolved("NOT_YET_ISSUED", b)
    selected = sorted(
        issued_roots,
        key=lambda c: (reg._parse_dt(c["issued_at"], name="issued_at"), int(c.get("version") or 1), c["claim_id"]),
    )[-1]
    if not _claim_in_binding_chain(selected, b):
        return _not_resolved("MISMATCH", b)
    if mode == "public" and not _public_readable(selected, observer_id or "public", when):
        return _generic_denied()
    effective, chain = _follow_corrections(selected, accept_corrections=b["accept_corrections"], as_of=when)
    if mode == "public" and not _public_readable(effective, observer_id or "public", when):
        return _generic_denied()
    # A pinned binding may intentionally fix an older version; without
    # accept_corrections the old version stays authoritative for this contract.
    validity = reg.claim_as_of_status(effective, when)
    accepted = True
    reason = ""
    if validity == reg.CLAIM_WITHDRAWN:
        accepted = False
        reason = "statement_withdrawn"
    elif validity == reg.CLAIM_EXPIRED:
        accepted = False
        reason = "statement_expired"
    elif validity == reg.CLAIM_SUPERSEDED:
        # Only possible when not following corrections (pinned/old version);
        # the contract chose that version, so it remains usable.
        reason = "pinned_superseded_version"
    if b["accepted_conclusions"] and str(effective.get("conclusion")) not in b["accepted_conclusions"]:
        accepted = False
        reason = "conclusion_not_accepted"
    if b["accepted_statement_kinds"] and str(effective.get("statement_kind")) not in b["accepted_statement_kinds"]:
        accepted = False
        reason = "statement_kind_not_accepted"
    if bool(effective.get("investigated")) is False and effective.get("conclusion") == reg.CONCLUSION_DEFAULT_PASS:
        # DEFAULT_PASS is readable/accepted as a procedural conclusion if the
        # binding's whitelist admits it; the flag is always surfaced.
        pass
    view = reg.public_claim_view(effective, when_iso)
    result = {
        "resolved": True,
        "accepted": bool(accepted),
        "readable": True,
        "generic": False,
        "status": validity,
        "reason": reason or ("accepted" if accepted else "not_accepted"),
        "binding": b,
        "view_mode": mode,
        "as_of": when_iso,
        "claim_id": effective["claim_id"],
        "root_claim_id": effective["root_claim_id"],
        "selected_claim_id": selected["claim_id"],
        "followed_corrections": effective["claim_id"] != selected["claim_id"],
        "accept_corrections": b["accept_corrections"],
        "accepted_conclusions": list(b["accepted_conclusions"]),
        "chain": _chain_summary(chain, when),
        "statement": view,
        # Top-level convenience fields (identical to ``statement`` values).
        "conclusion": view["conclusion"],
        "statement_kind": view["statement_kind"],
        "period_index": view["period_index"],
        "observation_start": view["observation_start"],
        "observation_end": view["observation_end"],
        "protocol_version": view["protocol_version"],
        "issued_at": view["issued_at"],
        "disclosed_at": view["disclosed_at"],
        "validity_status": view["validity_status"],
        "investigated": view["investigated"],
        "version": view["version"],
        "supersedes_claim_id": view["supersedes_claim_id"],
    }
    return result


def resolve_contract_reference(
    observer_id: str,
    contract_id: str,
    binding: Mapping[str, Any] | None = None,
    *,
    as_of: object | None = None,
) -> dict[str, Any]:
    """Resolve a binding that is listed in a readable contract's terms.

    Verifies both contract readability and that the exact binding appears in
    ``terms["attestation_bindings"]`` (the contract's accepted certification
    source).  A contract party reading a statement this way gets only the
    restricted projection, never working papers.  Unauthorised callers and
    missing contracts both receive the generic ``NOT_ACCESSIBLE`` result.
    """
    store.ensure_schema(readonly=True)
    row = _contract_row(contract_id)
    if row is None:
        return _generic_denied()
    if not contract_readable_by(observer_id, contract_id, row=row):
        return _generic_denied()
    terms = _contract_terms(row)
    bindings = extract_contract_bindings(terms)
    if binding is None:
        if len(bindings) == 1:
            chosen = bindings[0]
        else:
            raise reg.AttestationValidationError(
                "binding is required when the contract does not declare exactly one attestation binding"
            )
    else:
        try:
            candidate = normalize_binding(binding)
        except reg.AttestationError:
            return _generic_denied()
        if not any(_bindings_equivalent(item, candidate) for item in bindings):
            return _generic_denied()
        chosen = candidate
    return resolve_binding(chosen, as_of=as_of, observer_id=observer_id, contract_id=contract_id)
