"""Event-id idempotency contract for the rights registry.

``event_id`` is the caller-provided idempotency key of every rights mutation.
Retrying the *same* event id with the *same* semantics must return the original
receipt with ``idempotent=True`` and leave state untouched; reusing the event
id with different semantics must raise ``RightConflictError``; using a fresh
event id follows the normal state/version rules (so a repeated transfer,
consume, cancel or lock is rejected by status/version, and a duplicate issue is
rejected as an existing credential).

Semantics compared here are the effect-defining fields of each operation:
credential id, event type, actor, holder/from/to holder, and for issue the
immutable credential content (kind, issuer, subject, expiry, metadata); for
lock the requested ``lock_expires_at``.  Optimistic-precondition fields such as
``expected_version`` or the retry wall-clock ``now`` are deliberately not part
of the effect: a retry that re-reads the current version still addresses the
same already-committed event.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.db import close_connection, room_id_var
from ifrontier.infra.sqlite.rights import init_rights_schema
from ifrontier.services.rights import (
    RightConflictError,
    RightError,
    RightUnavailableError,
    RightVersionError,
    cancel_credential,
    consume_credential,
    get_credential,
    issue_credential,
    list_right_events,
    lock_credential,
    transfer_credential,
    unlock_credential,
)


NOW = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
FUTURE = NOW + timedelta(days=1)
ISSUER = "project:carrier"
HOLDER = "project:logistics"
BUYER = "project:bluegold"
OTHER = "project:bank"
CRED = "slot-idem"


@pytest.fixture
def isolated_rights(tmp_path, monkeypatch):
    room = f"rights-idem-{uuid4().hex[:10]}"
    token = room_id_var.set(room)
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    init_rights_schema()
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def _issue(
    *,
    credential_id: str = CRED,
    event_id: str | None = None,
    holder_id: str = HOLDER,
    kind: str = "SHIPPING_SLOT",
    subject_id: str = "voyage-idem-1",
    expires_at: datetime | None = FUTURE,
    metadata: dict | None = None,
) -> dict:
    return issue_credential(
        credential_id=credential_id,
        kind=kind,
        issuer_id=ISSUER,
        holder_id=holder_id,
        subject_id=subject_id,
        event_id=event_id or f"issue-{uuid4().hex}",
        expires_at=expires_at,
        actor_id=ISSUER,
        metadata=metadata,
        now=NOW,
    )


def _without_flag(receipt: dict) -> dict:
    return {key: value for key, value in receipt.items() if key != "idempotent"}


def _event_types(credential_id: str = CRED) -> list[str]:
    return [event["event_type"] for event in list_right_events(credential_id)]


# ---------------------------------------------------------------------------
# cancel: the historical defect (holder_id was compared against None).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("actor", [ISSUER, HOLDER])
def test_cancel_same_event_id_retry_is_idempotent(isolated_rights: str, actor: str) -> None:
    _issue()
    event_id = "cancel-stable-1"
    first = cancel_credential(
        credential_id=CRED, actor_id=actor, expected_version=1, event_id=event_id, now=NOW
    )
    assert first["idempotent"] is False
    assert first["event_type"] == "CANCELLED"
    assert first["version"] == 2
    assert first["holder_id"] == HOLDER

    retry = cancel_credential(
        credential_id=CRED, actor_id=actor, expected_version=1, event_id=event_id, now=NOW
    )
    assert retry["idempotent"] is True
    assert _without_flag(retry) == _without_flag(first)
    assert _event_types() == ["ISSUED", "CANCELLED"]
    view = get_credential(CRED, viewer_id=ISSUER, at=NOW)
    assert view is not None
    assert view["status"] == "CANCELLED"
    assert view["version"] == 2
    assert view["holder_id"] == HOLDER


def test_cancel_same_event_id_different_semantics_conflicts(isolated_rights: str) -> None:
    _issue()
    _issue(credential_id="slot-idem-2", subject_id="voyage-idem-2")
    event_id = "cancel-stable-2"
    cancel_credential(
        credential_id=CRED, actor_id=ISSUER, expected_version=1, event_id=event_id, now=NOW
    )

    # Same event id on another credential.
    with pytest.raises(RightConflictError):
        cancel_credential(
            credential_id="slot-idem-2",
            actor_id=ISSUER,
            expected_version=1,
            event_id=event_id,
            now=NOW,
        )
    # Same event id, same credential, different actor (the holder instead of issuer).
    with pytest.raises(RightConflictError):
        cancel_credential(
            credential_id=CRED, actor_id=HOLDER, expected_version=2, event_id=event_id, now=NOW
        )
    # Same event id reused by a different operation is also a conflict.
    with pytest.raises(RightConflictError):
        transfer_credential(
            credential_id="slot-idem-2",
            from_holder=HOLDER,
            to_holder=BUYER,
            expected_version=1,
            event_id=event_id,
            now=NOW,
        )
    with pytest.raises(RightConflictError):
        issue_credential(
            credential_id="slot-idem-3",
            kind="SHIPPING_SLOT",
            issuer_id=ISSUER,
            holder_id=HOLDER,
            subject_id="voyage-idem-3",
            event_id=event_id,
            expires_at=FUTURE,
            actor_id=ISSUER,
            now=NOW,
        )
    # The rejected attempts changed nothing.
    assert _event_types() == ["ISSUED", "CANCELLED"]
    assert _event_types("slot-idem-2") == ["ISSUED"]
    assert get_credential("slot-idem-2", viewer_id=ISSUER, at=NOW)["version"] == 1
    assert get_credential("slot-idem-2", viewer_id=ISSUER, at=NOW)["holder_id"] == HOLDER
    assert get_credential("slot-idem-3", viewer_id=ISSUER, at=NOW) is None


def test_cancel_with_new_event_id_after_cancel_is_rejected(isolated_rights: str) -> None:
    _issue()
    cancel_credential(
        credential_id=CRED, actor_id=ISSUER, expected_version=1, event_id="cancel-1", now=NOW
    )

    # Fresh event id, current version: status check rejects.
    with pytest.raises(RightUnavailableError):
        cancel_credential(
            credential_id=CRED, actor_id=ISSUER, expected_version=2, event_id="cancel-2", now=NOW
        )
    # Fresh event id, stale version: version check rejects.
    with pytest.raises(RightVersionError):
        cancel_credential(
            credential_id=CRED, actor_id=ISSUER, expected_version=1, event_id="cancel-3", now=NOW
        )
    # Fresh event id, unrelated actor: authorization rejects.
    with pytest.raises(RightError):
        cancel_credential(
            credential_id=CRED, actor_id=OTHER, expected_version=2, event_id="cancel-4", now=NOW
        )
    assert _event_types() == ["ISSUED", "CANCELLED"]
    view = get_credential(CRED, viewer_id=ISSUER, at=NOW)
    assert view["status"] == "CANCELLED"
    assert view["version"] == 2


# ---------------------------------------------------------------------------
# issue: daily retry is idempotent; changed credential content conflicts.
# ---------------------------------------------------------------------------


def test_issue_same_event_id_retry_is_idempotent(isolated_rights: str) -> None:
    event_id = "issue-stable-1"
    first = _issue(event_id=event_id, metadata={"scenario": "s1"})
    assert first["idempotent"] is False
    assert first["event_type"] == "ISSUED"
    assert first["version"] == 1

    retry = _issue(event_id=event_id, metadata={"scenario": "s1"})
    assert retry["idempotent"] is True
    assert _without_flag(retry) == _without_flag(first)
    assert _event_types() == ["ISSUED"]
    view = get_credential(CRED, viewer_id=HOLDER, at=NOW)
    assert view["status"] == "ACTIVE"
    assert view["version"] == 1
    assert view["holder_id"] == HOLDER


@pytest.mark.parametrize(
    "override",
    [
        {"holder_id": BUYER},
        {"kind": "OTHER_KIND"},
        {"subject_id": "voyage-other"},
        {"expires_at": FUTURE + timedelta(days=2)},
        {"metadata": {"scenario": "s2"}},
    ],
    ids=["holder", "kind", "subject", "expires", "metadata"],
)
def test_issue_same_event_id_different_semantics_conflicts(
    isolated_rights: str, override: dict
) -> None:
    event_id = "issue-stable-2"
    _issue(event_id=event_id)
    with pytest.raises(RightConflictError):
        _issue(event_id=event_id, **override)
    assert _event_types() == ["ISSUED"]
    view = get_credential(CRED, viewer_id=ISSUER, at=NOW)
    assert view["holder_id"] == HOLDER
    assert view["kind"] == "SHIPPING_SLOT"
    assert view["subject_id"] == "voyage-idem-1"
    assert view["expires_at"] == FUTURE.isoformat()
    assert view["version"] == 1


def test_issue_same_event_id_replay_still_works_after_transfer(isolated_rights: str) -> None:
    event_id = "issue-stable-3"
    first = _issue(event_id=event_id)
    transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id="xfer-after-issue",
        now=NOW,
    )
    # Replaying the original issue event returns its receipt; it must not
    # compare mutable state such as the current holder.
    replay = _issue(event_id=event_id)
    assert replay["idempotent"] is True
    assert _without_flag(replay) == _without_flag(first)
    view = get_credential(CRED, viewer_id=BUYER, at=NOW)
    assert view["holder_id"] == BUYER
    assert view["version"] == 2
    assert _event_types() == ["ISSUED", "TRANSFERRED"]


def test_issue_same_event_id_replay_after_deadline_is_idempotent(
    isolated_rights: str,
) -> None:
    event_id = "issue-stable-expired"
    expiring = NOW + timedelta(seconds=10)
    first = _issue(event_id=event_id, expires_at=expiring)
    assert first["idempotent"] is False

    # The replay arrives after the credential deadline; the committed original
    # receipt is still returned instead of being rejected as "already expired".
    replay = issue_credential(
        credential_id=CRED,
        kind="SHIPPING_SLOT",
        issuer_id=ISSUER,
        holder_id=HOLDER,
        subject_id="voyage-idem-1",
        event_id=event_id,
        expires_at=expiring,
        actor_id=ISSUER,
        now=NOW + timedelta(seconds=30),
    )
    assert replay["idempotent"] is True
    assert _without_flag(replay) == _without_flag(first)
    assert _event_types() == ["ISSUED"]
    # The replay itself does not write an expiry transition.
    view = get_credential(CRED, viewer_id=HOLDER, at=NOW + timedelta(seconds=30))
    assert view["status"] == "EXPIRED"
    assert _event_types() == ["ISSUED", "EXPIRED"]


def test_issue_with_new_event_id_on_existing_credential_still_conflicts(
    isolated_rights: str,
) -> None:
    _issue(event_id="issue-1")
    with pytest.raises(RightConflictError):
        _issue(event_id="issue-2")
    assert _event_types() == ["ISSUED"]


# ---------------------------------------------------------------------------
# transfer: retry returns the original receipt even after the state moves on.
# ---------------------------------------------------------------------------


def test_transfer_same_event_id_retry_is_idempotent(isolated_rights: str) -> None:
    _issue()
    event_id = "xfer-stable-1"
    first = transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert first["idempotent"] is False
    assert first["version"] == 2
    assert first["from_holder"] == HOLDER
    assert first["to_holder"] == BUYER

    retry = transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert retry["idempotent"] is True
    assert _without_flag(retry) == _without_flag(first)
    view = get_credential(CRED, viewer_id=BUYER, at=NOW)
    assert view["holder_id"] == BUYER
    assert view["version"] == 2
    assert _event_types() == ["ISSUED", "TRANSFERRED"]


def test_transfer_same_event_id_different_semantics_conflicts(isolated_rights: str) -> None:
    _issue()
    event_id = "xfer-stable-2"
    transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )

    # Different target for the same event id.
    with pytest.raises(RightConflictError):
        transfer_credential(
            credential_id=CRED,
            from_holder=HOLDER,
            to_holder=OTHER,
            expected_version=1,
            event_id=event_id,
            now=NOW,
        )
    # Different source (and therefore different actor) for the same event id.
    with pytest.raises(RightConflictError):
        transfer_credential(
            credential_id=CRED,
            from_holder=BUYER,
            to_holder=OTHER,
            expected_version=2,
            event_id=event_id,
            now=NOW,
        )
    view = get_credential(CRED, viewer_id=BUYER, at=NOW)
    assert view["holder_id"] == BUYER
    assert view["version"] == 2
    assert _event_types() == ["ISSUED", "TRANSFERRED"]


def test_transfer_same_event_id_on_other_credential_conflicts(isolated_rights: str) -> None:
    _issue()
    _issue(credential_id="slot-idem-2", subject_id="voyage-idem-2")
    event_id = "xfer-stable-3"
    transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    with pytest.raises(RightConflictError):
        transfer_credential(
            credential_id="slot-idem-2",
            from_holder=HOLDER,
            to_holder=BUYER,
            expected_version=1,
            event_id=event_id,
            now=NOW,
        )
    assert get_credential("slot-idem-2", viewer_id=HOLDER, at=NOW)["version"] == 1
    assert _event_types("slot-idem-2") == ["ISSUED"]


def test_transfer_same_event_id_replay_after_later_transfer(isolated_rights: str) -> None:
    _issue()
    event_id = "xfer-stable-4"
    first = transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    later = transfer_credential(
        credential_id=CRED,
        from_holder=BUYER,
        to_holder=OTHER,
        expected_version=2,
        event_id="xfer-later",
        now=NOW + timedelta(minutes=1),
    )
    assert later["version"] == 3

    replay = transfer_credential(
        credential_id=CRED,
        from_holder=HOLDER,
        to_holder=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert replay["idempotent"] is True
    assert _without_flag(replay) == _without_flag(first)
    view = get_credential(CRED, viewer_id=OTHER, at=NOW + timedelta(minutes=1))
    assert view["holder_id"] == OTHER
    assert view["version"] == 3
    assert _event_types() == ["ISSUED", "TRANSFERRED", "TRANSFERRED"]

    # A fresh event id still goes through normal version checking.
    with pytest.raises(RightVersionError):
        transfer_credential(
            credential_id=CRED,
            from_holder=OTHER,
            to_holder=BUYER,
            expected_version=2,
            event_id="xfer-stale",
            now=NOW + timedelta(minutes=2),
        )
    assert _event_types() == ["ISSUED", "TRANSFERRED", "TRANSFERRED"]


# ---------------------------------------------------------------------------
# lock / unlock: retry while still locked is idempotent; changed semantics conflict.
# ---------------------------------------------------------------------------


def test_lock_same_event_id_retry_while_locked_is_idempotent(isolated_rights: str) -> None:
    _issue()
    event_id = "lock-stable-1"
    lock_expires = NOW + timedelta(hours=1)
    first = lock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        locked_by=BUYER,
        expected_version=1,
        event_id=event_id,
        lock_expires_at=lock_expires,
        now=NOW,
    )
    assert first["idempotent"] is False
    assert first["version"] == 2

    # The retry happens while the credential is still LOCKED and must not be
    # rejected as "already locked".
    retry = lock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        locked_by=BUYER,
        expected_version=1,
        event_id=event_id,
        lock_expires_at=lock_expires,
        now=NOW + timedelta(seconds=10),
    )
    assert retry["idempotent"] is True
    assert _without_flag(retry) == _without_flag(first)
    view = get_credential(CRED, viewer_id=ISSUER, at=NOW + timedelta(seconds=10))
    assert view["status"] == "LOCKED"
    assert view["version"] == 2
    assert view["locked_by"] == BUYER
    assert view["lock_expires_at"] == lock_expires.isoformat()
    assert _event_types() == ["ISSUED", "LOCKED"]

    # A fresh event id while still locked is rejected by the normal status rule.
    with pytest.raises(RightUnavailableError):
        lock_credential(
            credential_id=CRED,
            holder_id=HOLDER,
            locked_by=BUYER,
            expected_version=2,
            event_id="lock-fresh",
            lock_expires_at=lock_expires,
            now=NOW + timedelta(seconds=10),
        )
    assert _event_types() == ["ISSUED", "LOCKED"]


@pytest.mark.parametrize(
    "override",
    [
        {"locked_by": ISSUER},
        {"holder_id": BUYER},
        {"lock_expires_at": NOW + timedelta(hours=2)},
    ],
    ids=["locked_by", "holder", "lock_expires_at"],
)
def test_lock_same_event_id_different_semantics_conflicts(
    isolated_rights: str, override: dict
) -> None:
    _issue()
    event_id = "lock-stable-2"
    params = {
        "holder_id": HOLDER,
        "locked_by": BUYER,
        "lock_expires_at": NOW + timedelta(hours=1),
    }
    lock_credential(
        credential_id=CRED,
        expected_version=1,
        event_id=event_id,
        now=NOW,
        **params,
    )
    with pytest.raises(RightConflictError):
        lock_credential(
            credential_id=CRED,
            expected_version=1,
            event_id=event_id,
            now=NOW,
            **{**params, **override},
        )
    view = get_credential(CRED, viewer_id=ISSUER, at=NOW)
    assert view["status"] == "LOCKED"
    assert view["version"] == 2
    assert view["locked_by"] == BUYER
    assert view["lock_expires_at"] == (NOW + timedelta(hours=1)).isoformat()
    assert _event_types() == ["ISSUED", "LOCKED"]


def test_lock_same_event_id_on_other_credential_conflicts(isolated_rights: str) -> None:
    _issue()
    _issue(credential_id="slot-idem-2", subject_id="voyage-idem-2")
    event_id = "lock-stable-3"
    lock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        locked_by=BUYER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    with pytest.raises(RightConflictError):
        lock_credential(
            credential_id="slot-idem-2",
            holder_id=HOLDER,
            locked_by=BUYER,
            expected_version=1,
            event_id=event_id,
            now=NOW,
        )
    assert _event_types("slot-idem-2") == ["ISSUED"]


def test_unlock_same_event_id_retry_is_idempotent(isolated_rights: str) -> None:
    _issue()
    lock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        locked_by=BUYER,
        expected_version=1,
        event_id="lock-before-unlock",
        now=NOW,
    )
    event_id = "unlock-stable-1"
    first = unlock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=2,
        event_id=event_id,
        now=NOW,
    )
    assert first["idempotent"] is False
    assert first["version"] == 3

    retry = unlock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=2,
        event_id=event_id,
        now=NOW,
    )
    assert retry["idempotent"] is True
    assert _without_flag(retry) == _without_flag(first)
    view = get_credential(CRED, viewer_id=HOLDER, at=NOW)
    assert view["status"] == "ACTIVE"
    assert view["version"] == 3
    assert _event_types() == ["ISSUED", "LOCKED", "UNLOCKED"]

    # Same event id but a different holder is a conflict.
    with pytest.raises(RightConflictError):
        unlock_credential(
            credential_id=CRED,
            holder_id=BUYER,
            expected_version=3,
            event_id=event_id,
            now=NOW,
        )
    # A fresh event id on an already ACTIVE credential is rejected by status.
    with pytest.raises(RightUnavailableError):
        unlock_credential(
            credential_id=CRED,
            holder_id=HOLDER,
            expected_version=3,
            event_id="unlock-fresh",
            now=NOW,
        )
    assert _event_types() == ["ISSUED", "LOCKED", "UNLOCKED"]


def test_unlock_same_event_id_on_other_credential_conflicts(isolated_rights: str) -> None:
    _issue()
    _issue(credential_id="slot-idem-2", subject_id="voyage-idem-2")
    for credential_id in (CRED, "slot-idem-2"):
        lock_credential(
            credential_id=credential_id,
            holder_id=HOLDER,
            locked_by=BUYER,
            expected_version=1,
            event_id=f"lock-{credential_id}",
            now=NOW,
        )
    event_id = "unlock-stable-2"
    unlock_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=2,
        event_id=event_id,
        now=NOW,
    )
    with pytest.raises(RightConflictError):
        unlock_credential(
            credential_id="slot-idem-2",
            holder_id=HOLDER,
            expected_version=2,
            event_id=event_id,
            now=NOW,
        )
    view = get_credential("slot-idem-2", viewer_id=HOLDER, at=NOW)
    assert view["status"] == "LOCKED"
    assert view["version"] == 2
    assert _event_types("slot-idem-2") == ["ISSUED", "LOCKED"]


# ---------------------------------------------------------------------------
# consume: idempotent retry, conflict on changed actor/holder, status rejection.
# ---------------------------------------------------------------------------


def test_consume_same_event_id_retry_is_idempotent(isolated_rights: str) -> None:
    _issue()
    event_id = "use-stable-1"
    first = consume_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert first["idempotent"] is False
    assert first["event_type"] == "USED"
    assert first["version"] == 2
    assert first["from_holder"] == HOLDER
    assert first["holder_id"] == HOLDER

    retry = consume_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert retry["idempotent"] is True
    assert _without_flag(retry) == _without_flag(first)
    view = get_credential(CRED, viewer_id=HOLDER, at=NOW)
    assert view["status"] == "USED"
    assert view["version"] == 2
    assert view["used_by"] == HOLDER
    assert _event_types() == ["ISSUED", "USED"]


def test_consume_same_event_id_different_semantics_conflicts(isolated_rights: str) -> None:
    _issue()
    event_id = "use-stable-2"
    consume_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    with pytest.raises(RightConflictError):
        consume_credential(
            credential_id=CRED,
            holder_id=OTHER,
            expected_version=2,
            event_id=event_id,
            now=NOW,
        )
    with pytest.raises(RightConflictError):
        consume_credential(
            credential_id=CRED,
            holder_id=HOLDER,
            expected_version=2,
            event_id=event_id,
            actor_id=OTHER,
            now=NOW,
        )
    assert _event_types() == ["ISSUED", "USED"]


def test_consume_with_new_event_id_after_use_is_rejected(isolated_rights: str) -> None:
    _issue()
    consume_credential(
        credential_id=CRED,
        holder_id=HOLDER,
        expected_version=1,
        event_id="use-1",
        now=NOW,
    )
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=CRED,
            holder_id=HOLDER,
            expected_version=2,
            event_id="use-2",
            now=NOW,
        )
    # The status check precedes the version check for consume, so a stale
    # expected_version on a USED credential is also rejected as unavailable.
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=CRED,
            holder_id=HOLDER,
            expected_version=1,
            event_id="use-3",
            now=NOW,
        )
    assert _event_types() == ["ISSUED", "USED"]
