"""Shared helpers for P0.3 certification-failure contract tests.

Every helper drives the real services against an isolated SQLite room (see
``attestation_fixture.env``); no default database, network or online model is
touched and no economic outcome is written directly.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping, Sequence

from attestation_fixture import (
    T1,
    T1_30,
    T2,
    base_request,
    open_case,
)
from attestation_contract_reference_support import (
    PARTIES,
    PROTOCOL,
    _binding,
    _cash_transfer,
    _create_rule_contract,
    _eq,
    _ne,
    _ref,
    _rule,
    _service,
    _terms,
)

# Extra economic-clock anchors local to the failure scenarios.
T1_20 = "2026-12-17T10:20:00+00:00"
T1_31 = "2026-12-17T10:31:00+00:00"
T1_35 = "2026-12-17T10:35:00+00:00"
T1_36 = "2026-12-17T10:36:00+00:00"
T1_37 = "2026-12-17T10:37:00+00:00"
T1_40 = "2026-12-17T10:40:00+00:00"
T2_1 = "2026-12-17T11:01:00+00:00"
T2_10 = "2026-12-17T11:10:00+00:00"

CLIENT = "user:client"
SUBJECT = "user:subject"
BOND = "registry:default:bond"

CHALLENGE_POLICY = {
    "deposit": 300.0,
    "eligible": ["PARTIES"],
    "max_challenges": 1,
    "on_uphold": {
        "review_fee": 100.0,
        "review_fee_payer": "CHALLENGER",
        "forfeit_to_service": 50.0,
    },
    "on_overturn": {
        "review_fee": 60.0,
        "review_fee_payer": "SERVICE",
        "payout_amount": 200.0,
        "payout_to": "CHALLENGER",
    },
    "on_insufficient": {"review_fee": 80.0, "review_fee_payer": "SPLIT"},
}


def _periodic_case(
    env,
    svc,
    *,
    key: str,
    obs_start: str = T1,
    obs_end: str = T2,
    interval: int = 1800,
    grace: int = 0,
    miss_after: int = 600,
    challenge_window_seconds: int = 300,
    **overrides,
) -> str:
    request = base_request(
        mode="PERIODIC",
        observation_start=obs_start,
        observation_end=obs_end,
        report_interval_seconds=interval,
        report_grace_seconds=grace,
        report_miss_after_seconds=miss_after,
        challenge_window_seconds=challenge_window_seconds,
    )
    request.update(overrides)
    request.pop("fee", None)
    return open_case(svc, request=request, request_key=key, now=obs_start)


def _submit_material(
    svc, case_id: str, *, key: str, signals: Sequence[str], now: str = T1
) -> str:
    material = svc.submit_material(
        case_id=case_id,
        actor_id=CLIENT,
        title=f"working paper {key}",
        text=f"SECRET-WORKING-PAPER-{key}",
        content={"signals": list(signals)},
        visibility="CASE_PARTIES",
        request_key=f"{key}-material",
        now=now,
    )
    return material["material_id"]


def _periodic_binding(
    case_id: str,
    *,
    period_index: int | None = 0,
    window_start: str = T1,
    window_end: str = T1_30,
    claim_id: str | None = None,
    accept_corrections: bool = False,
    conclusions: Sequence[str] = ("FOUND",),
) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "case_id": case_id,
        "observation_start": window_start,
        "observation_end": window_end,
        "protocol_version": PROTOCOL,
        "accept_corrections": bool(accept_corrections),
        "accepted_conclusions": list(conclusions),
    }
    if period_index is not None:
        binding["period_index"] = int(period_index)
    if claim_id is not None:
        binding["claim_id"] = claim_id
    return binding


def _one_rule_contract(
    contracts,
    *,
    binding: Mapping[str, Any],
    condition: Mapping[str, Any],
    quantity: float = 100.0,
    rule_id: str = "r1",
    from_account: str = "user:alice",
    to_account: str = "user:bob",
    title: str = "certification failure contract",
) -> str:
    ref = _ref(binding)
    terms = _terms(
        [binding],
        [
            _rule(
                rule_id,
                condition,
                [
                    _cash_transfer(
                        quantity,
                        from_account=from_account,
                        to_account=to_account,
                    )
                ],
            )
        ],
    )
    return _create_rule_contract(contracts, terms=terms, title=title)


def _plain_rule_contract(contracts, *, quantity: float = 10.0, title: str = "unrelated plain contract") -> str:
    terms = {"rules": [_rule("r1", True, [_cash_transfer(quantity)])]}
    return _create_rule_contract(contracts, terms=terms, title=title)


def _cash(env, account: str) -> float:
    return env.cash(account)


def _deferred(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        event
        for event in events
        if event.get("evaluated") is False
        and event.get("executed") is False
        and str(event.get("reason") or "") == "attestation pending"
    ]


async def _wait_until(predicate, *, timeout: float = 8.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition was not reached before timeout")
