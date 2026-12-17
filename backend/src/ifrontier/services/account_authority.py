"""Minimal account-controller and account-read authorization rules.

Conventions used by the current room model (no owner column exists on
``accounts``):

* ``user:<name>`` is controlled and readable by ``user:<name>``.
* ``project:<name>`` is controlled by ``user:<name>``.  The project identity
  itself may read its own state (service/host views) but cannot by itself
  authorize a debit unless a matching user controller signs.
* All other accounts (``external:*``, ``case:*``, settlement pools, etc.) are
  controlled by their own identity for trusted scenario/service operations.

Debit authorization and evidence visibility are separate decisions: a party
may read a contract's terms without being allowed to read another account's
balance, position, right availability or variable readings.
"""

from __future__ import annotations

from typing import Iterable


def normalize_identity(value: object) -> str:
    return str(value or "").strip().lower()


def normalize_account(value: object) -> str:
    return str(value or "").strip().lower()


def account_controller_actors(account_id: object) -> set[str]:
    """Identities whose signature/authorization can bind this account's debits."""
    aid = normalize_account(account_id)
    if not aid:
        return set()
    if aid.startswith("user:"):
        return {aid}
    if aid.startswith("project:"):
        suffix = aid.split(":", 1)[1]
        return {f"user:{suffix}"} if suffix else set()
    return {aid}


def account_readable_by(observer: object, account_id: object) -> bool:
    """Whether an observer may read an account's detailed private state."""
    obs = normalize_identity(observer)
    aid = normalize_account(account_id)
    if not obs or not aid:
        return False
    if obs == aid:
        return True
    return obs in account_controller_actors(aid)


def controller_set_for_accounts(accounts: Iterable[object]) -> set[str]:
    out: set[str] = set()
    for account in accounts:
        out.update(account_controller_actors(account))
    return out
