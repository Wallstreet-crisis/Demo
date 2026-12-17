"""Attestation bond reservations, real ledger payments and escrowed fee release/refund."""

from __future__ import annotations

from typing import Any, Mapping
from uuid import NAMESPACE_URL, uuid4, uuid5

from ifrontier.infra.sqlite.ledger import ContractTransfer, apply_contract_transfers, get_snapshot
from ifrontier.services.account_authority import normalize_account
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry_common import (
    BondCapacityError,
    PaymentError,
    RESERVATION_ACTIVE,
    RESERVATION_CONSUMED,
    RESERVATION_RELEASED,
    _PAYMENT_JSON,
    _decode,
    _deny,
    _load_case,
    _load_service,
    _parse_dt,
)
from ifrontier.services.attestation_registry_views import _case_is_readable


class _FinanceRegistryMixin:
    """Real-money side of attestation: bond capacity, reservations, payments and fees."""

    def _active_reserved_for_account(self, bond_account: str) -> float:
        rows = store.list_rows(
            store.TABLE_BOND_RESERVATIONS,
            where="bond_account = ? AND status = ?",
            params=(str(bond_account), RESERVATION_ACTIVE),
        )
        return round(sum(float(r["amount"]) for r in rows), 6)

    def _bond_capacity(self, service: Mapping[str, Any]) -> dict[str, Any]:
        account = str(service.get("bond_account") or "")
        cash = self._account_cash(account)
        reserved = self._active_reserved_for_account(account) if account else 0.0
        return {
            "bond_account": account,
            "bonded_cash": round(cash, 6),
            "reserved": round(reserved, 6),
            "available": round(max(0.0, cash - reserved), 6),
        }

    def _reserve_bond(
        self,
        service: Mapping[str, Any],
        *,
        ref_kind: str,
        ref_id: str,
        amount: float,
        now_iso: str,
        note: str = "",
    ) -> dict[str, Any] | None:
        if amount <= 1e-9:
            return None
        existing_rows = store.list_rows(
            store.TABLE_BOND_RESERVATIONS,
            where="ref_kind = ? AND ref_id = ?",
            params=(ref_kind, ref_id),
            limit=1,
        )
        if existing_rows:
            return dict(existing_rows[0])
        capacity = self._bond_capacity(service)
        if amount > float(capacity["available"]) + 1e-9:
            raise BondCapacityError(
                "service bond capacity is insufficient for this pledge "
                f"(available {capacity['available']}, requested {amount})"
            )
        reservation_id = str(uuid4())
        row = {
            "reservation_id": reservation_id,
            "service_id": service["service_id"],
            "bond_account": service["bond_account"],
            "ref_kind": ref_kind,
            "ref_id": ref_id,
            "amount": round(float(amount), 6),
            "consumed_amount": 0.0,
            "released_amount": 0.0,
            "status": RESERVATION_ACTIVE,
            "created_at": now_iso,
            "closed_at": None,
            "note": note,
        }
        store.insert_row(store.TABLE_BOND_RESERVATIONS, row)
        return row

    def _close_reservation(
        self,
        reservation_id: object,
        *,
        consumed: float = 0.0,
        now_iso: str,
        note: str = "",
    ) -> dict[str, Any] | None:
        row = store.get_row(store.TABLE_BOND_RESERVATIONS, "reservation_id", str(reservation_id or ""))
        if row is None:
            return None
        if str(row["status"]) != RESERVATION_ACTIVE:
            return dict(row)
        amount = float(row["amount"])
        consumed_amt = round(min(max(0.0, float(consumed)), amount), 6)
        released = round(amount - consumed_amt, 6)
        status = RESERVATION_CONSUMED if consumed_amt > 1e-9 else RESERVATION_RELEASED
        store.update_row(
            store.TABLE_BOND_RESERVATIONS,
            "reservation_id",
            row["reservation_id"],
            {
                "consumed_amount": consumed_amt,
                "released_amount": released,
                "status": status,
                "closed_at": now_iso,
                "note": (str(row.get("note") or "") + ("; " if row.get("note") else "") + note).strip("; "),
            },
        )
        return store.get_row(store.TABLE_BOND_RESERVATIONS, "reservation_id", row["reservation_id"])

    def _reservation_for(self, *, ref_kind: str, ref_id: str) -> dict[str, Any] | None:
        rows = store.list_rows(
            store.TABLE_BOND_RESERVATIONS,
            where="ref_kind = ? AND ref_id = ?",
            params=(ref_kind, ref_id),
            limit=1,
        )
        return dict(rows[0]) if rows else None

    def _apply_payment(
        self,
        *,
        payment_key: str,
        from_account: str,
        to_account: str,
        amount: float,
        kind: str,
        case_id: str | None = None,
        challenge_id: str | None = None,
        now_iso: str,
        actor_id: object | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Apply one real CASH transfer with a stable business key.

        Idempotent: replaying the same ``payment_key`` returns the existing
        payment and never moves money again.  Accounts must already exist;
        no value is ever created, and the ledger row and payment record commit
        in the same transaction as the calling state change.
        """
        existing = store.get_row(store.TABLE_PAYMENTS, "payment_key", payment_key)
        if existing is not None:
            out = _decode(existing, _PAYMENT_JSON)
            out["idempotent"] = True
            out["applied"] = False
            return out
        amount_f = round(float(amount), 6)
        if amount_f < -1e-9:
            raise PaymentError("payment amount must be non-negative")
        if amount_f <= 1e-9:
            return {"payment_key": payment_key, "amount": 0.0, "applied": False, "idempotent": False}
        src = normalize_account(from_account)
        dst = normalize_account(to_account)
        for account in (src, dst):
            try:
                get_snapshot(account)
            except ValueError as exc:
                raise PaymentError(f"account {account} does not exist") from exc
        payment_id = str(uuid5(NAMESPACE_URL, f"ifrontier:attestation:payment:{payment_key}"))
        event_id = f"attestation-pay:{payment_id}"
        try:
            apply_contract_transfers(
                transfers=[
                    ContractTransfer(
                        from_account_id=src,
                        to_account_id=dst,
                        asset_type="CASH",
                        symbol="CASH",
                        quantity=amount_f,
                    )
                ],
                event_id=event_id,
            )
        except ValueError as exc:
            raise PaymentError(f"payment {payment_key} failed: {exc}") from exc
        now_dt = _parse_dt(now_iso, name="now")
        row = {
            "payment_id": payment_id,
            "payment_key": payment_key,
            "case_id": case_id,
            "challenge_id": challenge_id,
            "kind": kind,
            "from_account": src,
            "to_account": dst,
            "amount": amount_f,
            "event_id": event_id,
            "status": "APPLIED",
            "created_at": now_iso,
            "note": note,
            "metadata_json": {},
        }
        store.insert_row(store.TABLE_PAYMENTS, row)
        self._emit(
            "attestation.payment",
            actor_id=actor_id,
            payload={
                "payment_key": payment_key,
                "kind": kind,
                "amount": amount_f,
                "from_account": src,
                "to_account": dst,
                "case_id": case_id,
                "challenge_id": challenge_id,
            },
            now=now_dt,
        )
        stored = _decode(store.get_row(store.TABLE_PAYMENTS, "payment_key", payment_key), _PAYMENT_JSON)
        stored["idempotent"] = False
        stored["applied"] = True
        return stored

    def list_payments(self, *, observer_id: str, case_id: str) -> list[dict[str, Any]]:
        """Case readers may see the case's real payment trail (no hidden money)."""
        store.ensure_schema(readonly=True)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not _case_is_readable(observer_id, case, service=service, reviewer=reviewer):
            _deny()
        rows = store.list_rows(store.TABLE_PAYMENTS, where="case_id = ?", params=(case_id,), order_by="created_at ASC, payment_id ASC")
        return [_decode(row, _PAYMENT_JSON) for row in rows]

    def _release_fee(self, case: Mapping[str, Any], *, now_iso: str, actor_id: object | None = None) -> None:
        if str(case.get("fee_status")) != "ESCROWED":
            return
        service = _load_service(case["service_id"])
        if service is None:
            return
        fee = float(case.get("fee") or 0.0)
        if fee <= 1e-9:
            store.update_row(store.TABLE_CASES, "case_id", case["case_id"], {"fee_status": "NONE"})
            return
        self._apply_payment(
            payment_key=f"case:{case['case_id']}:fee_release",
            from_account=case["escrow_account"],
            to_account=service["operating_account"],
            amount=fee,
            kind="FEE_RELEASE",
            case_id=case["case_id"],
            now_iso=now_iso,
            actor_id=actor_id,
            note="fee released to the issuing service after a statement was issued",
        )
        store.update_row(store.TABLE_CASES, "case_id", case["case_id"], {"fee_status": "RELEASED"})

    def _refund_fee(self, case: Mapping[str, Any], *, now_iso: str, actor_id: object | None = None) -> None:
        if str(case.get("fee_status")) != "ESCROWED":
            return
        fee = float(case.get("fee") or 0.0)
        if fee <= 1e-9:
            store.update_row(store.TABLE_CASES, "case_id", case["case_id"], {"fee_status": "NONE"})
            return
        self._apply_payment(
            payment_key=f"case:{case['case_id']}:fee_refund",
            from_account=case["escrow_account"],
            to_account=case["fee_payer"],
            amount=fee,
            kind="FEE_REFUND",
            case_id=case["case_id"],
            now_iso=now_iso,
            actor_id=actor_id,
            note="escrowed fee refunded because no statement was issued",
        )
        store.update_row(store.TABLE_CASES, "case_id", case["case_id"], {"fee_status": "REFUNDED"})
