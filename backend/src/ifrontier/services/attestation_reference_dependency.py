"""Read-only computation-failure dependency detection for attestation references.

Split out of :mod:`ifrontier.services.attestation_reference` (P0.3 / P7 line
budget).  The public entry points are re-exported by ``attestation_reference``
so existing imports stay compatible:

* ``attestation_cycle_failed()`` - is a whole-tick failure marker active?
* ``binding_dependency_deferred(binding, as_of=..., contract_id=..., snapshot=...)``
  - does this binding's result for the current cycle depend on a failed
    certification computation (adapter FAILED/PENDING, local tick/review
    exception, or cycle crash)?
* ``FailureSnapshot`` / ``new_dependency_snapshot()`` - per-execution read cache
  used by ``ContractService.run_rules`` so repeated refs/rules do not rescan
  failure rows/claims.  A snapshot is created fresh per ``run_rules`` call and
  never reused across ticks, so a changed failure state is always observed.

All reads are pure: no adapter calls, writes or events.  Ordinary READY /
COMMITTED results (including NOT_FOUND / NO_REPORT / INSUFFICIENT_MATERIAL /
DEFAULT_PASS / NOT_YET_ISSUED) never defer; fixed historical versions (pinned
claim or unpinned root that does not follow corrections) are not blocked by
local failures of a later period/review.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from ifrontier.infra.sqlite import attestations as store
from ifrontier.services import attestation_registry as reg

__all__ = [
    "FailureSnapshot",
    "new_dependency_snapshot",
    "attestation_cycle_failed",
    "binding_dependency_deferred",
]

# Synthetic failure markers are stored in ``attestation_decisions`` under this
# reserved prefix (see ``attestation_service_failures``).  Adapter decisions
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


def _reference():
    """Lazy module access to avoid an import cycle with attestation_reference."""

    from ifrontier.services import attestation_reference as reference

    return reference


def _all_claims(case_id: str) -> list[dict[str, Any]]:
    return _reference()._all_claims(case_id)


def _root_candidates(
    case_id: str,
    binding: Mapping[str, Any],
    claims: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    return _reference()._root_candidates(case_id, binding, claims)


def _claim_matches_binding(claim: Mapping[str, Any], binding: Mapping[str, Any]) -> bool:
    """Structural membership check fast path (mirrors _claim_in_binding_chain).

    ``_binding_target_state`` calls this for an already-loaded claim; doing it
    locally avoids the reference helper's extra ``_load_claim`` query per ref.
    """

    if str(claim.get("case_id")) != binding.get("case_id"):
        return False
    if str(claim.get("protocol_version")) != binding.get("protocol_version"):
        return False
    if binding.get("claim_id") and claim.get("claim_id") != binding["claim_id"]:
        return False
    if binding.get("period_index") is not None and claim.get("period_index") != binding.get("period_index"):
        return False
    if binding.get("observation_start") and binding.get("observation_end"):
        if (
            claim.get("observation_start") != binding["observation_start"]
            or claim.get("observation_end") != binding["observation_end"]
        ):
            return False
    return True


class FailureSnapshot:
    """Per-execution cache of failure rows and claims (never shared across ticks)."""

    __slots__ = ("_failure_rows", "_claims", "_cycle_failed")

    def __init__(self) -> None:
        self._failure_rows: dict[str, list[dict[str, Any]]] = {}
        self._claims: dict[str, list[dict[str, Any]]] = {}
        self._cycle_failed: bool | None = None

    def cycle_failed(self) -> bool:
        if self._cycle_failed is None:
            store.ensure_schema(readonly=True)
            row = store.get_row(store.TABLE_DECISIONS, "decision_key", _CYCLE_FAILURE_KEY)
            self._cycle_failed = row is not None and str(row.get("status")) in _ACTIVE_FAILURE_STATUSES
        return bool(self._cycle_failed)

    def rows_for_case(self, case_id: str) -> list[dict[str, Any]]:
        key = str(case_id)
        cached = self._failure_rows.get(key)
        if cached is None:
            cached = store.list_rows(
                store.TABLE_DECISIONS,
                where="case_id = ? AND status IN ('FAILED', 'PENDING')",
                params=(key,),
                order_by="updated_at ASC, rowid ASC",
            )
            self._failure_rows[key] = cached
        return cached

    def claims_for_case(self, case_id: str) -> list[dict[str, Any]]:
        key = str(case_id)
        cached = self._claims.get(key)
        if cached is None:
            cached = _all_claims(key)
            self._claims[key] = cached
        return cached


def new_dependency_snapshot() -> FailureSnapshot:
    """Create a fresh per-execution snapshot (call once at ``run_rules`` start)."""

    return FailureSnapshot()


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


def _root_claim_exists(
    claims: Sequence[Mapping[str, Any]], when: datetime, *, period_index: int | None = None
) -> bool:
    """Whether an already-issued *root* statement exists (as of ``when``).

    A root claim is the original statement of a chain; once it is committed,
    an earlier adapter FAILED/PENDING attempt for that period/case is resolved
    (either by a later retry or by a procedural NO_REPORT/INCOMPLETE record)
    and must no longer defer contracts.
    """

    for claim in claims:
        if claim.get("root_claim_id") != claim.get("claim_id"):
            continue
        if period_index is not None and claim.get("period_index") != period_index:
            continue
        if _claim_issued(claim, when):
            return True
    return False


def _challenge_target_period(
    challenge: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]
) -> int | None:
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
        if period is not None and _root_claim_exists(claims, when, period_index=int(period)):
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
        claim = next(
            (item for item in claims if str(item.get("claim_id")) == claim_id),
            None,
        )
        if claim is None:
            claim = reg._load_claim(claim_id)
        if claim is not None and str(claim.get("case_id")) == case_id:
            period = claim.get("period_index")
            target_period = int(period) if period is not None else None
            fixed = bool(
                _claim_issued(claim, when)
                and not binding["accept_corrections"]
                and _claim_matches_binding(claim, binding)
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


def attestation_cycle_failed(*, snapshot: FailureSnapshot | None = None) -> bool:
    """Whether a whole-tick failure marker is currently active (read-only)."""

    if snapshot is not None:
        return snapshot.cycle_failed()
    store.ensure_schema(readonly=True)
    row = store.get_row(store.TABLE_DECISIONS, "decision_key", _CYCLE_FAILURE_KEY)
    return row is not None and str(row.get("status")) in _ACTIVE_FAILURE_STATUSES


def binding_dependency_deferred(
    binding: Mapping[str, Any],
    *,
    as_of: object | None = None,
    contract_id: str | None = None,
    snapshot: FailureSnapshot | None = None,
) -> dict[str, Any]:
    """Whether ``binding`` must defer because this cycle's result is unknown.

    Pure read-only check over persistent markers; no writes, no adapter calls
    and no events.  Returns ``{"deferred": bool, "reason": ..., "failure_kind":
    ..., "period_index": ..., "case_id": ...}``.  Ordinary READY/COMMITTED
    results, missing reports and DEFAULT_PASS never defer.  A whole-cycle
    failure marker defers every attestation reference conservatively; local
    failures only defer bindings whose bound case/period/claim/version is
    actually affected, while fixed historical versions keep evaluating.

    ``snapshot`` is the optional per-execution cache created by
    :func:`new_dependency_snapshot`; omit it for a fresh read.
    """

    normalized = _reference().normalize_binding(binding)
    when = reg._now(as_of) if as_of is not None else reg._now()
    case_id = str(normalized["case_id"])
    cache = snapshot if snapshot is not None else FailureSnapshot()
    if cache.cycle_failed():
        return {
            "deferred": True,
            "reason": _FAILURE_REASONS["cycle"],
            "failure_kind": "cycle",
            "period_index": None,
            "case_id": case_id,
        }
    rows = cache.rows_for_case(case_id)
    if not rows:
        return {
            "deferred": False,
            "reason": None,
            "failure_kind": None,
            "period_index": None,
            "case_id": case_id,
        }
    claims = cache.claims_for_case(case_id)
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
            if _binding_matches_period(normalized, int(failure_period), case, target_period):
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
                if binding_period is not None and int(binding_period) != int(failure_period):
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
