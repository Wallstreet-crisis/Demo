"""Signed-controller authorization for contract outgoing transfer legs.

Every outgoing economic leg of a contract (``from`` of CASH / EQUITY / RIGHT
transfers, both top-level ``terms.transfers`` and each rule's
``actions.transfers``) must be authorized by a signature of the account's
controller recorded in the contract's ``signed_parties``.

The controller mapping lives in :mod:`ifrontier.services.account_authority`:

* ``user:<name>``    -> ``user:<name>``
* ``project:<name>`` -> ``user:<name>`` (the project identity itself cannot
  authorize a debit)
* other/self-held accounts (``external:*``, settlement pools, ...) -> the
  account identity itself

Authorization is derived only from actual signatures (``signed_parties``), not
from being the creator, the trigger caller, a required-but-unsigned signer or
an invited party.  The payer may be a different party from the creator or
trigger caller: the check never requires ``payer == caller``.

The helper is deliberately pure and read-only: it never moves funds, changes
contract state or appends events.  Callers raise before any mutation when a
leg is unauthorized.
"""

from __future__ import annotations

from typing import Any, Iterable

from ifrontier.services.account_authority import (
    account_controller_actors,
    normalize_account,
    normalize_identity,
)

__all__ = [
    "ContractDebitAuthorizationError",
    "collect_outgoing_legs",
    "is_controller_signed",
    "assert_terms_debits_authorized",
]


class ContractDebitAuthorizationError(ValueError):
    """Raised when an outgoing transfer leg has no signed controller."""


def _identity_variants(value: object) -> set[str]:
    """Aliases treated as the same player identity.

    Case and surrounding whitespace are ignored everywhere.  ``user:<name>``
    and the legacy short ``<name>`` are the same player (matching the existing
    auth conventions), while ``project:<name>`` and ``external:<name>`` stay
    distinct identities.
    """
    norm = normalize_identity(value)
    if not norm:
        return set()
    variants = {norm}
    if norm.startswith("user:"):
        plain = norm[len("user:") :]
        if plain:
            variants.add(plain)
    elif ":" not in norm:
        variants.add(f"user:{norm}")
    return variants


def _signed_identity_set(signed_parties: Iterable[object] | None) -> set[str]:
    out: set[str] = set()
    for value in signed_parties or []:
        out.update(_identity_variants(value))
    return out


def is_controller_signed(account_id: object, signed_parties: Iterable[object] | None) -> bool:
    """Whether one of ``account_id``'s controllers has signed the contract."""
    controllers = account_controller_actors(account_id)
    if not controllers:
        return False
    signed = _signed_identity_set(signed_parties)
    if not signed:
        return False
    return any(_identity_variants(controller) & signed for controller in controllers)


def _iter_transfer_items(transfers: Any, *, context: str) -> Iterable[tuple[str, dict[str, Any]]]:
    if not isinstance(transfers, list):
        return
    for index, item in enumerate(transfers):
        if isinstance(item, dict):
            yield f"{context}.transfers[{index}]", item


def collect_outgoing_legs(terms: Any) -> list[tuple[str, str]]:
    """Extract every declared outgoing leg's payer account.

    Returns ``(context, from_account)`` pairs for the top-level ``transfers``
    list and for every rule's ``actions.transfers`` list.  Legs are collected
    regardless of schedule, condition or quantity (including computed and
    zero-valued quantities): authorization is a property of the account that
    is named as payer, not of whether this particular evaluation happens to
    move a positive amount.

    Malformed structures are ignored here so the existing parser/ledger keeps
    reporting its own errors; a declared leg with a missing/empty ``from`` is
    still reported as an empty payer and therefore rejected as unauthorized.
    """
    if not isinstance(terms, dict):
        return []

    legs: list[tuple[str, str]] = []

    for context, item in _iter_transfer_items(terms.get("transfers"), context="transfers"):
        raw_from = item.get("from")
        legs.append((context, normalize_account(raw_from) if raw_from is not None else ""))

    rules = terms.get("rules")
    if isinstance(rules, list):
        for r_index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            actions = rule.get("actions")
            if not isinstance(actions, dict):
                continue
            rule_id = str(rule.get("rule_id") or "").strip() or f"#{r_index}"
            context = f"rules[{rule_id}].actions"
            for leg_context, item in _iter_transfer_items(actions.get("transfers"), context=context):
                raw_from = item.get("from")
                legs.append((leg_context, normalize_account(raw_from) if raw_from is not None else ""))

    return legs


def assert_terms_debits_authorized(
    terms: Any,
    signed_parties: Iterable[object] | None,
) -> None:
    """Raise ``ValueError`` if any outgoing leg lacks a signed controller."""
    problems: list[str] = []
    for context, account_id in collect_outgoing_legs(terms):
        if not account_id:
            problems.append(f"{context}: transfer leg is missing a payer account")
            continue
        if is_controller_signed(account_id, signed_parties):
            continue
        controllers = sorted(account_controller_actors(account_id))
        controller_text = ", ".join(controllers) if controllers else "(none)"
        problems.append(
            f"{context}: payer {account_id!r} requires a signature from controller "
            f"{controller_text}; that controller has not signed this contract"
        )
    if problems:
        raise ContractDebitAuthorizationError(
            "contract debit authorization missing (outgoing legs not signed): "
            + "; ".join(problems)
        )
