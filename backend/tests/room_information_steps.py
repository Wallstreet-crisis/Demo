"""Shared HTTP action helpers for the formal-room information-economy scenarios.

Every helper here drives the **real application entrypoints** (``/contracts/*``,
``/information/*``) with the token actor resolved by the server, and never
imports or calls ``AttestationService.tick`` / ``review_challenge``.  The only
non-HTTP helpers are the world/evidence seeders in the scenario test files,
which are explicitly labelled as input seeds.

The late-report and seventh-guarantee acceptance tests share these helpers so
that both keep the real HTTP body shapes and idempotency keys in one place.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from room_scenario_support import event_key


# ---------------------------------------------------------------------------
# Contracts (real ledger transfers)
# ---------------------------------------------------------------------------


def cash_transfer(frm: str, to: str, quantity: float) -> dict[str, Any]:
    return {
        "from": frm,
        "to": to,
        "asset_type": "CASH",
        "symbol": "CASH",
        "quantity": float(quantity),
    }


def create_contract(
    env,
    room: str,
    *,
    actor: str,
    kind: str,
    title: str,
    terms: Mapping[str, Any],
    parties: Sequence[str],
    required_signers: Sequence[str],
    trigger_policy: Mapping[str, Any] | None = None,
) -> str:
    """Create → sign (each required signer) → activate through HTTP."""

    body: dict[str, Any] = {
        "actor_id": actor,
        "kind": kind,
        "title": title,
        "terms": dict(terms),
        "parties": list(parties),
        "required_signers": list(required_signers),
    }
    if trigger_policy is not None:
        body["trigger_policy"] = dict(trigger_policy)
    created = env.request("POST", "/contracts/create", room=room, actor=actor, json=body)
    contract_id = created.json()["contract_id"]
    for signer in required_signers:
        env.request(
            "POST",
            f"/contracts/{contract_id}/sign",
            room=room,
            actor=signer,
            json={"signer": signer},
        )
    env.request(
        "POST",
        f"/contracts/{contract_id}/activate",
        room=room,
        actor=actor,
        json={"actor_id": actor},
    )
    return contract_id


def settled_event_id(env, room: str, contract_id: str) -> str:
    """Find the contract's real settlement event id (read-only DB lookup)."""

    rows = [
        e
        for e in env.events(room, contract_id=contract_id)
        if "settled" in event_key(e["event_type"])
    ]
    if not rows:
        raise AssertionError(f"no contract.settled event for {contract_id} in room {room}")
    return str(rows[-1]["event_id"])


def pay_once(
    env,
    room: str,
    *,
    payer: str,
    payee: str,
    amount: float,
    title: str,
    parties: Sequence[str] | None = None,
    required_signers: Sequence[str] | None = None,
    actor: str | None = None,
    kind: str = "SERVICE",
    note: str | None = None,
) -> tuple[str, str]:
    """Create/sign/activate/settle a real one-shot CASH payment over HTTP.

    Returns ``(contract_id, settled_event_id)``.  The settlement event id is the
    real receipt reference used by the evidence/reference route.
    """

    party_list = list(parties or [payer, payee])
    signers = list(required_signers or party_list)
    terms: dict[str, Any] = {"transfers": [cash_transfer(payer, payee, amount)]}
    if note:
        terms["note"] = note
    contract_id = create_contract(
        env,
        room,
        actor=actor or payer,
        kind=kind,
        title=title,
        terms=terms,
        parties=party_list,
        required_signers=signers,
    )
    env.request(
        "POST",
        f"/contracts/{contract_id}/settle",
        room=room,
        actor=actor or payer,
        json={"actor_id": actor or payer},
    )
    return contract_id, settled_event_id(env, room, contract_id)


def bond_funding_contract(
    env,
    room: str,
    *,
    payer: str,
    bond_account: str,
    amount: float,
    title: str,
) -> str:
    """Fund a service bond account from a player's own cash (real transfer)."""

    contract_id, _event_id = pay_once(
        env,
        room,
        payer=payer,
        payee=bond_account,
        amount=amount,
        title=title,
        parties=[payer, bond_account],
        required_signers=[payer],
        note="real bond funding; no money is minted",
    )
    return contract_id


# ---------------------------------------------------------------------------
# Attestation requests / cases / materials / challenges
# ---------------------------------------------------------------------------


def open_case(
    env,
    room: str,
    *,
    actor: str,
    service_id: str,
    request: Mapping[str, Any],
    request_key: str,
    operator: str | None = None,
    accept_key: str | None = None,
) -> dict[str, Any]:
    """Request → (player agency: operator ACCEPT) → client accept, over HTTP."""

    created = env.request(
        "POST",
        "/information/attestation/requests",
        room=room,
        actor=actor,
        json={
            "service_id": service_id,
            "request": dict(request),
            "request_key": request_key,
        },
    ).json()
    quote_id = str(created["quote_id"])
    status = str(created.get("status"))
    offered: dict[str, Any] | None = None
    if status == "REQUESTED":
        if not operator:
            raise AssertionError(
                f"service {service_id} did not auto-offer and no operator was given"
            )
        offered = env.request(
            "POST",
            f"/information/attestation/requests/{quote_id}/respond",
            room=room,
            actor=operator,
            json={
                "decision": "ACCEPT",
                "note": "player agency accepts in acceptance scenario",
                "request_key": f"{request_key}:respond",
            },
        ).json()
        status = str(offered.get("status"))
        if status != "OFFERED":
            raise AssertionError(f"operator ACCEPT did not yield OFFERED: {offered}")
    if status != "OFFERED":
        raise AssertionError(f"request did not reach OFFERED for {service_id}: {created}")
    accepted = env.request(
        "POST",
        f"/information/attestation/requests/{quote_id}/accept",
        room=room,
        actor=actor,
        json={"request_key": accept_key or f"{request_key}:accept"},
    ).json()
    if not accepted.get("case_id"):
        raise AssertionError(f"accept did not open a case: {accepted}")
    return {
        "quote_id": quote_id,
        "case_id": str(accepted["case_id"]),
        "created": created,
        "offered": offered,
        "accepted": accepted,
    }


def submit_material(
    env,
    room: str,
    *,
    actor: str,
    case_id: str,
    title: str,
    text: str = "",
    content: Mapping[str, Any] | None = None,
    visibility: str = "CASE_PARTIES",
    authorized_readers: Sequence[str] | None = None,
    replaces_material_id: str | None = None,
    request_key: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": title,
        "text": text,
        "content": dict(content or {}),
        "visibility": visibility,
        "request_key": request_key,
    }
    if authorized_readers:
        body["authorized_readers"] = list(authorized_readers)
    if replaces_material_id:
        body["replaces_material_id"] = replaces_material_id
    return env.request(
        "POST",
        f"/information/attestation/cases/{case_id}/materials",
        room=room,
        actor=actor,
        json=body,
    ).json()


def declare(
    env,
    room: str,
    *,
    actor: str,
    text: str,
    declared_at: str,
    subject_ref: str | None = None,
    request_key: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {"text": text, "declared_at": declared_at, "request_key": request_key}
    if subject_ref:
        body["subject_ref"] = subject_ref
    return env.request(
        "POST", "/information/evidence/declarations", room=room, actor=actor, json=body
    ).json()


def reference_evidence(env, room: str, *, actor: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    return env.request(
        "POST", "/information/evidence/reference", room=room, actor=actor, json=dict(payload)
    ).json()


def build_pack(
    env,
    room: str,
    *,
    actor: str,
    items: Sequence[Mapping[str, Any]],
    request_key: str,
    purpose: str = "CASE",
    case_id: str | None = None,
    title: str = "",
    summary: str = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "items": [dict(item) for item in items],
        "purpose": purpose,
        "title": title,
        "summary": summary,
        "request_key": request_key,
    }
    if case_id:
        body["case_id"] = case_id
    return env.request(
        "POST", "/information/evidence/packs", room=room, actor=actor, json=body
    ).json()


def submit_pack(
    env,
    room: str,
    *,
    actor: str,
    pack_id: str,
    case_id: str,
    request_key: str,
    adapter_signals: Mapping[str, Sequence[str]] | None = None,
    item_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"case_id": case_id, "request_key": request_key}
    if adapter_signals is not None:
        body["adapter_signals"] = {str(k): list(v) for k, v in adapter_signals.items()}
    if item_ids is not None:
        body["item_ids"] = list(item_ids)
    return env.request(
        "POST", f"/information/evidence/packs/{pack_id}/submit", room=room, actor=actor, json=body
    ).json()


def disclose_pack(
    env,
    room: str,
    *,
    actor: str,
    pack_id: str,
    request_key: str,
    scope_type: str = "PUBLIC",
    scope_ref: str | None = None,
    item_ids: Sequence[str] | None = None,
    reader_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"scope_type": scope_type, "request_key": request_key}
    if scope_ref:
        body["scope_ref"] = scope_ref
    if item_ids is not None:
        body["item_ids"] = list(item_ids)
    if reader_ids:
        body["reader_ids"] = list(reader_ids)
    return env.request(
        "POST", f"/information/evidence/packs/{pack_id}/disclose", room=room, actor=actor, json=body
    ).json()


def file_challenge(
    env,
    room: str,
    *,
    actor: str,
    case_id: str,
    grounds: str,
    request_key: str,
    claim_id: str | None = None,
    pack_id: str | None = None,
    materials: Sequence[Mapping[str, Any]] | None = None,
    adapter_signals: Mapping[str, Sequence[str]] | None = None,
    expect: int | Sequence[int] = 200,
) -> Any:
    """File a challenge over HTTP; returns parsed JSON (or raw response if expect flag)."""

    body: dict[str, Any] = {"grounds": grounds, "request_key": request_key}
    if claim_id:
        body["claim_id"] = claim_id
    if pack_id:
        body["pack_id"] = pack_id
    if materials is not None:
        body["materials"] = [dict(m) for m in materials]
    if adapter_signals is not None:
        body["adapter_signals"] = {str(k): list(v) for k, v in adapter_signals.items()}
    response = env.request(
        "POST",
        f"/information/attestation/cases/{case_id}/challenges",
        room=room,
        actor=actor,
        json=body,
        expect=expect,
    )
    return response.json()


# ---------------------------------------------------------------------------
# Service registration / reads
# ---------------------------------------------------------------------------


def register_service(
    env,
    room: str,
    *,
    operator: str,
    service_id: str,
    display_name: str,
    pricing: Mapping[str, Any] | None = None,
    capabilities: Sequence[str] | None = None,
    domains: Sequence[str] | None = None,
    liability_limit: float = 0.0,
    reviewer_service_id: str | None = None,
    terms: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    request_key: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "service_id": service_id,
        "display_name": display_name,
        "pricing": dict(pricing or {}),
        "capabilities": list(capabilities or ["NO_OBJECTION", "EXCEPTION"]),
        "domains": list(domains or ["guarantee", "credit"]),
        "liability_limit": float(liability_limit),
        "request_key": request_key,
    }
    if reviewer_service_id:
        body["reviewer_service_id"] = reviewer_service_id
    if terms:
        body["terms"] = dict(terms)
    if metadata:
        body["metadata"] = dict(metadata)
    return env.request(
        "POST", "/information/attestation/services", room=room, actor=operator, json=body
    ).json()


def get_case(env, room: str, actor: str, case_id: str) -> dict[str, Any]:
    return env.request(
        "GET", f"/information/attestation/cases/{case_id}", room=room, actor=actor
    ).json()["case"]


def get_claim(env, room: str, actor: str, claim_id: str) -> dict[str, Any]:
    return env.request(
        "GET", f"/information/attestation/claims/{claim_id}", room=room, actor=actor
    ).json()["claim"]


def get_challenge(env, room: str, actor: str, challenge_id: str) -> dict[str, Any]:
    return env.request(
        "GET", f"/information/attestation/challenges/{challenge_id}", room=room, actor=actor
    ).json()["challenge"]


def list_claims(env, room: str, actor: str, case_id: str) -> list[dict[str, Any]]:
    return env.request(
        "GET", f"/information/attestation/cases/{case_id}/claims", room=room, actor=actor
    ).json()["items"]


def list_materials(
    env, room: str, actor: str, case_id: str, *, include_content: bool = True
) -> list[dict[str, Any]]:
    return env.request(
        "GET",
        f"/information/attestation/cases/{case_id}/materials",
        room=room,
        actor=actor,
        params={"include_content": "true" if include_content else "false"},
    ).json()["items"]


def get_pack(env, room: str, actor: str, pack_id: str, *, expect: int | Sequence[int] = 200) -> Any:
    return env.request(
        "GET", f"/information/evidence/packs/{pack_id}", room=room, actor=actor, expect=expect
    )


def get_credit(env, room: str, actor: str, subject: str, **params: Any) -> dict[str, Any]:
    return env.request(
        "GET", f"/information/credit/{subject}", room=room, actor=actor, params=params or None
    ).json()


def get_guarantees(
    env,
    room: str,
    actor: str,
    subject: str,
    *,
    case_ids: Sequence[str] | None = None,
    expect: int | Sequence[int] = 200,
) -> Any:
    params: dict[str, Any] = {}
    if case_ids is not None:
        params["case_ids"] = ",".join(case_ids)
    return env.request(
        "GET",
        f"/information/credit/{subject}/guarantees",
        room=room,
        actor=actor,
        params=params or None,
        expect=expect,
    )


def get_binding(env, room: str, actor: str, contract_id: str, *, expect: int = 200) -> Any:
    return env.request(
        "GET",
        f"/information/contracts/{contract_id}/attestation-bindings",
        room=room,
        actor=actor,
        expect=expect,
    )


__all__ = [
    "bond_funding_contract",
    "build_pack",
    "cash_transfer",
    "create_contract",
    "declare",
    "disclose_pack",
    "file_challenge",
    "get_binding",
    "get_case",
    "get_challenge",
    "get_claim",
    "get_credit",
    "get_guarantees",
    "get_pack",
    "list_claims",
    "list_materials",
    "open_case",
    "pay_once",
    "reference_evidence",
    "register_service",
    "settled_event_id",
    "submit_material",
    "submit_pack",
]
