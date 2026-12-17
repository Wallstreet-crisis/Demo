"""Verifiable, transferable, single-use rights.

First production caller: the blue-gold backup shipping slot.  A right is bound
to a room-local credential record with an immutable issuer and subject, a
mutable holder and version, an optional expiry and a single-use consume path.
Screenshots, chat retellings and news copies are only text; settlement must
use the credential id and expected version checked against this registry.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

from ifrontier.infra.sqlite import rights as rights_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, savepoint, transaction
from ifrontier.services.game_time import economic_now, parse_time_utc


KIND_SHIPPING_SLOT = "SHIPPING_SLOT"
STATUSES = {"ACTIVE", "LOCKED", "USED", "CANCELLED", "EXPIRED"}


class RightError(ValueError):
    pass


class RightConflictError(RightError):
    pass


class RightUnavailableError(RightError):
    pass


class RightVersionError(RightError):
    pass


@contextmanager
def _atomic_write() -> Iterator[Any]:
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn):
            yield conn
    else:
        with transaction() as tx:
            yield tx


def _now_value(now: datetime | str | None) -> datetime:
    return parse_time_utc(now, name="now") if now is not None else economic_now()


def _norm_account(value: object, *, name: str) -> str:
    text = str(value or "").strip().lower()
    if not text:
        raise RightError(f"{name} is required")
    return text


def _parse_event_time(value: object) -> datetime | None:
    try:
        return parse_time_utc(value)
    except ValueError:
        return None


def _is_expired(row: dict[str, Any], now: datetime) -> bool:
    raw = row.get("expires_at")
    if not raw:
        return False
    dt = _parse_event_time(raw)
    return dt is not None and now >= dt


def _refresh_row(conn: Any, row: dict[str, Any], now: datetime) -> dict[str, Any]:
    now_iso = now.isoformat()
    current = row
    if str(current["status"]) == "LOCKED":
        raw_lock_exp = current.get("lock_expires_at")
        lock_exp = _parse_event_time(raw_lock_exp) if raw_lock_exp else None
        if lock_exp is not None and now >= lock_exp:
            version = int(current["version"]) + 1
            event_id = f"lock_release:{current['credential_id']}:{current['version']}"
            conn.execute(
                "UPDATE rights SET status='ACTIVE', locked_by=NULL, lock_expires_at=NULL, version=? "
                "WHERE credential_id=?",
                (version, current["credential_id"]),
            )
            if rights_db.get_right_event(event_id) is None:
                rights_db.insert_right_event(
                    event_id=event_id,
                    credential_id=str(current["credential_id"]),
                    event_type="LOCK_RELEASED",
                    version=version,
                    occurred_at=now_iso,
                    actor_id="system",
                    holder_id=str(current["holder_id"]),
                )
            current = rights_db.get_right_row(str(current["credential_id"])) or current
    if str(current["status"]) in {"ACTIVE", "LOCKED"} and _is_expired(current, now):
        version = int(current["version"]) + 1
        event_id = f"expire:{current['credential_id']}:{current['version']}"
        conn.execute(
            "UPDATE rights SET status='EXPIRED', locked_by=NULL, lock_expires_at=NULL, version=? "
            "WHERE credential_id=?",
            (version, current["credential_id"]),
        )
        if rights_db.get_right_event(event_id) is None:
            rights_db.insert_right_event(
                event_id=event_id,
                credential_id=str(current["credential_id"]),
                event_type="EXPIRED",
                version=version,
                occurred_at=now_iso,
                actor_id="system",
                holder_id=str(current["holder_id"]),
            )
        current = rights_db.get_right_row(str(current["credential_id"])) or current
    return current


def _row_view(row: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    return {
        "credential_id": str(row["credential_id"]),
        "kind": str(row["kind"]),
        "issuer_id": str(row["issuer_id"]),
        "holder_id": str(row["holder_id"]),
        "subject_id": str(row["subject_id"]),
        "expires_at": row.get("expires_at"),
        "version": int(row["version"]),
        "status": str(row["status"]),
        "locked_by": row.get("locked_by"),
        "lock_expires_at": row.get("lock_expires_at"),
        "used_at": row.get("used_at"),
        "used_by": row.get("used_by"),
        "valid": str(row["status"]) == "ACTIVE" and not _is_expired(row, now),
    }


def _event_receipt(row: dict[str, Any], *, idempotent: bool = False) -> dict[str, Any]:
    payload = {
        "event_id": str(row["event_id"]),
        "credential_id": str(row["credential_id"]),
        "event_type": str(row["event_type"]),
        "version": int(row["version"]),
        "from_holder": row.get("from_holder"),
        "to_holder": row.get("to_holder"),
        "holder_id": row.get("holder_id"),
        "occurred_at": str(row["occurred_at"]),
        "actor_id": row.get("actor_id"),
        "idempotent": idempotent,
    }
    return payload


def _same_event(
    prior: dict[str, Any],
    *,
    credential_id: str,
    event_type: str,
    actor_id: str,
    from_holder: str | None = None,
    to_holder: str | None = None,
    holder_id: str | None = None,
) -> bool:
    return (
        str(prior["credential_id"]) == credential_id
        and str(prior["event_type"]) == event_type
        and str(prior.get("actor_id") or "") == actor_id
        and (prior.get("from_holder") or None) == from_holder
        and (prior.get("to_holder") or None) == to_holder
        and (prior.get("holder_id") or None) == holder_id
    )


def _same_issue_state(
    existing: dict[str, Any] | None,
    *,
    kind: str,
    issuer: str,
    subject: str,
    expires_iso: str | None,
    metadata: dict[str, Any] | None,
) -> bool:
    """Whether the stored credential content matches an issue replay.

    The ISSUED event row only carries actor/holder, so replaying an issue with
    changed immutable content (kind, subject, expiry, metadata) must be caught
    against the credential row.  Mutable state (holder/status/version) is
    deliberately ignored: replaying the original issue after a transfer still
    returns the original receipt.
    """
    if existing is None:
        return True
    if str(existing.get("kind") or "") != kind:
        return False
    if str(existing.get("issuer_id") or "") != issuer:
        return False
    if str(existing.get("subject_id") or "") != subject:
        return False
    if (existing.get("expires_at") or None) != expires_iso:
        return False
    try:
        stored_metadata = json.loads(str(existing.get("metadata_json") or "{}"))
        wanted_metadata = json.loads(json.dumps(metadata or {}, ensure_ascii=False))
    except (TypeError, ValueError):
        return False
    return stored_metadata == wanted_metadata


def _prior_lock_expiry(prior: dict[str, Any]) -> tuple[bool, str | None]:
    """Read the remembered lock expiry from a LOCKED event payload, if present.

    Older rows predate the payload field; for those the expiry is unknown and
    replay falls back to the actor/holder comparison only.
    """
    raw = prior.get("payload_json")
    if not raw:
        return False, None
    try:
        payload = json.loads(str(raw))
    except (TypeError, ValueError):
        return False, None
    if not isinstance(payload, dict) or "lock_expires_at" not in payload:
        return False, None
    value = payload.get("lock_expires_at")
    return True, (str(value) if value is not None else None)


def issue_credential(
    *,
    credential_id: str,
    kind: str,
    issuer_id: str,
    holder_id: str,
    subject_id: str,
    event_id: str,
    expires_at: datetime | str | None = None,
    actor_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    cid = str(credential_id or "").strip()
    if not cid:
        raise RightError("credential_id is required")
    kind_u = str(kind or "").strip().upper()
    if not kind_u:
        raise RightError("kind is required")
    issuer = _norm_account(issuer_id, name="issuer_id")
    holder = _norm_account(holder_id, name="holder_id")
    subject = str(subject_id or "").strip()
    if not subject:
        raise RightError("subject_id is required")
    event_id = str(event_id or "").strip()
    if not event_id:
        raise RightError("event_id is required")
    actor = _norm_account(actor_id or issuer, name="actor_id")
    if actor != issuer:
        raise RightError("only the issuer can issue this right")
    now_dt = _now_value(now)
    expires_iso = (
        parse_time_utc(expires_at, name="expires_at").isoformat()
        if expires_at is not None
        else None
    )
    with _atomic_write() as conn:
        conn.execute("UPDATE rights SET version = version WHERE credential_id = ?", (cid,))
        prior_event = rights_db.get_right_event(event_id)
        if prior_event is not None:
            existing = rights_db.get_right_row(cid)
            if _same_event(
                prior_event,
                credential_id=cid,
                event_type="ISSUED",
                actor_id=actor,
                to_holder=holder,
                holder_id=holder,
            ) and _same_issue_state(
                existing,
                kind=kind_u,
                issuer=issuer,
                subject=subject,
                expires_iso=expires_iso,
                metadata=metadata,
            ):
                return _event_receipt(prior_event, idempotent=True)
            raise RightConflictError("event_id already used with different semantics")
        # Expiry is only validated for a new issue; an idempotent replay above
        # must still return its receipt after the deadline has passed.
        if expires_iso is not None and parse_time_utc(expires_iso) <= now_dt:
            raise RightError("credential already expired")
        existing = rights_db.get_right_row(cid)
        if existing is not None:
            raise RightConflictError("credential already exists")
        conn.execute(
            """
            INSERT INTO rights(
                credential_id, kind, issuer_id, holder_id, subject_id, expires_at,
                version, status, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, 1, 'ACTIVE', ?)
            """,
            (cid, kind_u, issuer, holder, subject, expires_iso, json.dumps(metadata or {}, ensure_ascii=False)),
        )
        rights_db.insert_right_event(
            event_id=event_id,
            credential_id=cid,
            event_type="ISSUED",
            version=1,
            occurred_at=now_dt.isoformat(),
            actor_id=actor,
            to_holder=holder,
            holder_id=holder,
        )
        return _event_receipt(rights_db.get_right_event(event_id) or {})


def get_credential(
    credential_id: str,
    *,
    viewer_id: str | None = None,
    at: datetime | str | None = None,
) -> dict[str, Any] | None:
    now_dt = _now_value(at)
    with _atomic_write() as conn:
        row = rights_db.get_right_row(str(credential_id))
        if row is None:
            return None
        row = _refresh_row(conn, row, now_dt)
        view = _row_view(row, now=now_dt)
        if viewer_id is not None:
            viewer = _norm_account(viewer_id, name="viewer_id")
            if viewer not in {view["holder_id"], view["issuer_id"]}:
                # Unauthorised viewers can verify existence/validity but do not
                # receive holder, issuer, lock or usage details.
                return {
                    "credential_id": view["credential_id"],
                    "kind": view["kind"],
                    "subject_id": view["subject_id"],
                    "version": view["version"],
                    "valid": view["valid"],
                    "holder_visible": False,
                }
        return view


def verify_credential(
    credential_id: str,
    *,
    holder_id: str,
    subject_id: str | None = None,
    at: datetime | str | None = None,
) -> dict[str, Any]:
    now_dt = _now_value(at)
    holder = _norm_account(holder_id, name="holder_id")
    with _atomic_write() as conn:
        row = rights_db.get_right_row(str(credential_id))
        if row is None:
            return {"valid": False, "reason": "UNKNOWN_CREDENTIAL", "credential_id": str(credential_id)}
        row = _refresh_row(conn, row, now_dt)
        if str(row["holder_id"]) != holder:
            return {"valid": False, "reason": "HOLDER_MISMATCH", "credential_id": str(credential_id)}
        if subject_id is not None and str(row["subject_id"]) != str(subject_id).strip():
            return {"valid": False, "reason": "SUBJECT_MISMATCH", "credential_id": str(credential_id)}
        if str(row["status"]) == "LOCKED":
            return {
                "valid": False,
                "reason": "LOCKED",
                "credential_id": str(credential_id),
                "version": int(row["version"]),
            }
        if str(row["status"]) != "ACTIVE":
            return {
                "valid": False,
                "reason": str(row["status"]),
                "credential_id": str(credential_id),
                "version": int(row["version"]),
            }
        return {
            "valid": True,
            "reason": "OK",
            "credential_id": str(credential_id),
            "version": int(row["version"]),
            "valid_until": row.get("expires_at"),
            "subject_id": str(row["subject_id"]),
        }


def transfer_credential(
    *,
    credential_id: str,
    from_holder: str,
    to_holder: str,
    expected_version: int,
    event_id: str,
    actor_id: str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    return _mutate_credential(
        credential_id=credential_id,
        event_id=event_id,
        event_type="TRANSFERRED",
        actor_id=actor_id or from_holder,
        expected_version=expected_version,
        now=now,
        from_holder=_norm_account(from_holder, name="from_holder"),
        to_holder=_norm_account(to_holder, name="to_holder"),
    )


def lock_credential(
    *,
    credential_id: str,
    holder_id: str,
    locked_by: str,
    expected_version: int,
    event_id: str,
    lock_expires_at: datetime | str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    holder = _norm_account(holder_id, name="holder_id")
    locker = _norm_account(locked_by, name="locked_by")
    now_dt = _now_value(now)
    lock_exp_iso = (
        parse_time_utc(lock_expires_at, name="lock_expires_at").isoformat()
        if lock_expires_at is not None
        else None
    )
    with _atomic_write() as conn:
        conn.execute("UPDATE rights SET version = version WHERE credential_id = ?", (credential_id,))
        row = rights_db.get_right_row(str(credential_id))
        if row is None:
            raise RightUnavailableError("credential not found")
        prior = rights_db.get_right_event(event_id)
        if prior is not None:
            if not _same_event(
                prior,
                credential_id=str(credential_id),
                event_type="LOCKED",
                actor_id=locker,
                holder_id=holder,
            ):
                raise RightConflictError("event_id already used with different semantics")
            has_prior_expiry, prior_expiry = _prior_lock_expiry(prior)
            if has_prior_expiry and prior_expiry != lock_exp_iso:
                raise RightConflictError("event_id already used with different semantics")
            # Replaying the lock event must not be rejected as "already locked"
            # while the lock it created is still in force.
            return _event_receipt(prior, idempotent=True)
        if str(row["status"]) == "LOCKED":
            lock_exp = _parse_event_time(row.get("lock_expires_at"))
            if lock_exp is not None and now_dt >= lock_exp:
                row = _refresh_row(conn, row, now_dt)
            else:
                raise RightUnavailableError("credential already locked")
        row = _refresh_row(conn, row, now_dt)
        if str(row["holder_id"]) != holder:
            raise RightError("holder mismatch")
        if int(row["version"]) != int(expected_version):
            raise RightVersionError("credential version changed")
        if str(row["status"]) != "ACTIVE":
            raise RightUnavailableError(f"credential is {row['status']}")
        version = int(row["version"]) + 1
        conn.execute(
            "UPDATE rights SET status='LOCKED', locked_by=?, lock_expires_at=?, version=? WHERE credential_id=?",
            (locker, lock_exp_iso, version, credential_id),
        )
        rights_db.insert_right_event(
            event_id=event_id,
            credential_id=str(credential_id),
            event_type="LOCKED",
            version=version,
            occurred_at=now_dt.isoformat(),
            actor_id=locker,
            holder_id=holder,
            payload_json=json.dumps({"lock_expires_at": lock_exp_iso}, ensure_ascii=False),
        )
        return _event_receipt(rights_db.get_right_event(event_id) or {})


def unlock_credential(
    *,
    credential_id: str,
    holder_id: str,
    expected_version: int,
    event_id: str,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    holder = _norm_account(holder_id, name="holder_id")
    now_dt = _now_value(now)
    with _atomic_write() as conn:
        conn.execute("UPDATE rights SET version = version WHERE credential_id = ?", (credential_id,))
        row = rights_db.get_right_row(str(credential_id))
        if row is None:
            raise RightUnavailableError("credential not found")
        prior = rights_db.get_right_event(event_id)
        if prior is not None:
            if _same_event(prior, credential_id=str(credential_id), event_type="UNLOCKED", actor_id=holder, holder_id=holder):
                return _event_receipt(prior, idempotent=True)
            raise RightConflictError("event_id already used with different semantics")
        if str(row["holder_id"]) != holder:
            raise RightError("holder mismatch")
        if int(row["version"]) != int(expected_version):
            raise RightVersionError("credential version changed")
        if str(row["status"]) != "LOCKED":
            raise RightUnavailableError(f"credential is {row['status']}")
        version = int(row["version"]) + 1
        conn.execute(
            "UPDATE rights SET status='ACTIVE', locked_by=NULL, lock_expires_at=NULL, version=? WHERE credential_id=?",
            (version, credential_id),
        )
        rights_db.insert_right_event(
            event_id=event_id,
            credential_id=str(credential_id),
            event_type="UNLOCKED",
            version=version,
            occurred_at=now_dt.isoformat(),
            actor_id=holder,
            holder_id=holder,
        )
        return _event_receipt(rights_db.get_right_event(event_id) or {})


def _mutate_credential(
    *,
    credential_id: str,
    event_id: str,
    event_type: str,
    actor_id: str,
    expected_version: int,
    now: datetime | str | None,
    from_holder: str | None = None,
    to_holder: str | None = None,
    consume: bool = False,
) -> dict[str, Any]:
    cid = str(credential_id or "").strip()
    event_id = str(event_id or "").strip()
    if not cid or not event_id:
        raise RightError("credential_id and event_id are required")
    actor = _norm_account(actor_id, name="actor_id")
    now_dt = _now_value(now)
    with _atomic_write() as conn:
        conn.execute("UPDATE rights SET version = version WHERE credential_id = ?", (cid,))
        row = rights_db.get_right_row(cid)
        if row is None:
            raise RightUnavailableError("credential not found")
        prior = rights_db.get_right_event(event_id)
        if prior is not None:
            if _same_event(
                prior,
                credential_id=cid,
                event_type=event_type,
                actor_id=actor,
                from_holder=from_holder,
                to_holder=to_holder,
                holder_id=from_holder if from_holder is not None else None,
            ):
                return _event_receipt(prior, idempotent=True)
            raise RightConflictError("event_id already used with different semantics")
        row = _refresh_row(conn, row, now_dt)
        if str(row["holder_id"]) != actor:
            raise RightError("actor/holder mismatch")
        if consume:
            if str(row["status"]) != "ACTIVE":
                raise RightUnavailableError(f"credential is {row['status']}")
            if int(row["version"]) != int(expected_version):
                raise RightVersionError("credential version changed")
            version = int(row["version"]) + 1
            conn.execute(
                "UPDATE rights SET status='USED', used_at=?, used_by=?, version=? WHERE credential_id=?",
                (now_dt.isoformat(), actor, version, cid),
            )
            rights_db.insert_right_event(
                event_id=event_id,
                credential_id=cid,
                event_type="USED",
                version=version,
                occurred_at=now_dt.isoformat(),
                actor_id=actor,
                from_holder=from_holder,
                holder_id=str(row["holder_id"]),
            )
            return _event_receipt(rights_db.get_right_event(event_id) or {})
        if str(row["status"]) != "ACTIVE":
            raise RightUnavailableError(f"credential is {row['status']}")
        if int(row["version"]) != int(expected_version):
            raise RightVersionError("credential version changed")
        if from_holder is None or to_holder is None:
            raise RightError("from_holder and to_holder are required")
        version = int(row["version"]) + 1
        conn.execute(
            "UPDATE rights SET holder_id=?, status='ACTIVE', locked_by=NULL, lock_expires_at=NULL, version=? "
            "WHERE credential_id=?",
            (to_holder, version, cid),
        )
        rights_db.insert_right_event(
            event_id=event_id,
            credential_id=cid,
            event_type=event_type,
            version=version,
            occurred_at=now_dt.isoformat(),
            actor_id=actor,
            from_holder=from_holder,
            to_holder=to_holder,
            holder_id=from_holder,
        )
        return _event_receipt(rights_db.get_right_event(event_id) or {})


def consume_credential(
    *,
    credential_id: str,
    holder_id: str,
    expected_version: int,
    event_id: str,
    actor_id: str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    holder = _norm_account(holder_id, name="holder_id")
    return _mutate_credential(
        credential_id=credential_id,
        event_id=event_id,
        event_type="USED",
        actor_id=actor_id or holder,
        expected_version=expected_version,
        now=now,
        from_holder=holder,
        consume=True,
    )


def cancel_credential(
    *,
    credential_id: str,
    actor_id: str,
    expected_version: int,
    event_id: str,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    cid = str(credential_id or "").strip()
    event_id = str(event_id or "").strip()
    actor = _norm_account(actor_id, name="actor_id")
    now_dt = _now_value(now)
    with _atomic_write() as conn:
        conn.execute("UPDATE rights SET version = version WHERE credential_id = ?", (cid,))
        row = rights_db.get_right_row(cid)
        if row is None:
            raise RightUnavailableError("credential not found")
        prior = rights_db.get_right_event(event_id)
        if prior is not None:
            if _same_event(
                prior,
                credential_id=cid,
                event_type="CANCELLED",
                actor_id=actor,
                holder_id=str(row["holder_id"]),
            ):
                return _event_receipt(prior, idempotent=True)
            raise RightConflictError("event_id already used with different semantics")
        row = _refresh_row(conn, row, now_dt)
        if actor not in {str(row["issuer_id"]), str(row["holder_id"])}:
            raise RightError("only issuer or holder can cancel")
        if int(row["version"]) != int(expected_version):
            raise RightVersionError("credential version changed")
        if str(row["status"]) not in {"ACTIVE", "LOCKED"}:
            raise RightUnavailableError(f"credential is {row['status']}")
        version = int(row["version"]) + 1
        conn.execute(
            "UPDATE rights SET status='CANCELLED', locked_by=NULL, lock_expires_at=NULL, version=? WHERE credential_id=?",
            (version, cid),
        )
        rights_db.insert_right_event(
            event_id=event_id,
            credential_id=cid,
            event_type="CANCELLED",
            version=version,
            occurred_at=now_dt.isoformat(),
            actor_id=actor,
            holder_id=str(row["holder_id"]),
        )
        return _event_receipt(rights_db.get_right_event(event_id) or {})


def list_right_events(credential_id: str) -> list[dict[str, Any]]:
    return rights_db.list_right_events(credential_id)
