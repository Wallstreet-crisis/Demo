from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import companies, db
from ifrontier.infra.sqlite.companies import current_company, init_company_schema
from ifrontier.infra.sqlite.securities import (
    get_security,
    load_securities_pool_from_env,
    upsert_security,
)
from ifrontier.services import company_facts
from ifrontier.services.company_facts import (
    SOURCE_CONFIRMED_WORLD_EVENT,
    SOURCE_PAYMENT_RECEIPT,
    record_company_fact,
)

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)


def _t(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


def _create_securities_table(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS securities (
            symbol TEXT PRIMARY KEY,
            sector TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'TRADABLE',
            seed_price REAL NOT NULL DEFAULT 1.0
        )
    """)


@pytest.fixture
def room(tmp_path, monkeypatch):
    room_id = f"company-facts-{uuid4().hex[:8]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    token = db.room_id_var.set(room_id)
    try:
        yield room_id
    finally:
        db.close_connection(room_id)
        db.room_id_var.reset(token)


@pytest.fixture
def company_db(room):
    conn = db.get_connection()
    with conn:
        _create_securities_table(conn)
        conn.execute(
            "INSERT OR IGNORE INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('AAA', 'TECH', 'TRADABLE', 10.0)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('BBB', 'FINANCE', 'TRADABLE', 20.0)"
        )
    init_company_schema()
    return room


@pytest.fixture
def trusted_fact():
    """Trusted-source fixture: only verified facts enter through the adapter.

    Defaults to a confirmed world event bound to issuer:AAA.  Tests that model a
    company-bound due-payment receipt pass SOURCE_PAYMENT_RECEIPT explicitly.
    """

    def _record(
        *,
        event_id: str,
        state: str,
        source_type: str = SOURCE_CONFIRMED_WORLD_EVENT,
        company_id: str = "issuer:AAA",
        symbol: str = "AAA",
        occurred_at: datetime = NOW,
        reason: str = "Trusted test fact",
        evidence: dict | None = None,
        now: datetime = NOW,
    ):
        return record_company_fact(
            event_id=event_id,
            source_type=source_type,
            company_id=company_id,
            symbol=symbol,
            state=state,
            occurred_at=occurred_at,
            reason=reason,
            evidence=evidence,
            now=now,
        )

    return _record


# --- Trusted evidence and binding -------------------------------------------------


def test_payment_receipt_binds_company_and_never_auto_liquidates_or_rescues(
    company_db, trusted_fact
):
    result = trusted_fact(
        event_id="receipt:aaa:coupon-2026-01",
        source_type=SOURCE_PAYMENT_RECEIPT,
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
        reason="Missed scheduled bond coupon",
        evidence={
            "obligation_id": "bond:AAA:2026-01",
            "receipt_id": "receipt:aaa:coupon-2026-01",
            "paid": False,
        },
    )
    assert result.outcome == companies.FACT_OUTCOME_APPLIED
    assert result.applied is True
    assert result.idempotent is False
    assert result.current_state == "DEFAULTED"
    assert result.fact["source_type"] == SOURCE_PAYMENT_RECEIPT
    assert result.fact["company_id"] == "issuer:AAA"
    assert result.fact["occurred_at"] == _t(0).isoformat()
    assert result.fact["recorded_at"] == _t(1).isoformat()
    assert result.fact["evidence"]["obligation_id"] == "bond:AAA:2026-01"

    company = current_company("AAA")
    assert company["state"] == "DEFAULTED"
    assert company["event_id"] == "receipt:aaa:coupon-2026-01"
    assert companies.current_state_occurred_at("AAA") == _t(0)

    # Default is not liquidation and not an automatic trading halt.  Passing
    # time alone never rescues or liquidates the issuer: no threshold, no free
    # funding, no implicit state write.
    assert get_security("AAA").status == "TRADABLE"
    assert current_company("AAA")["state"] == "DEFAULTED"


def test_recovery_and_restructuring_require_explicit_evidence_and_keep_old_history(
    company_db, trusted_fact
):
    trusted_fact(
        event_id="receipt:aaa:default",
        source_type=SOURCE_PAYMENT_RECEIPT,
        state="DEFAULTED",
        occurred_at=_t(0),
    )

    # A payment receipt proves paid/missed obligations only; it cannot declare
    # distress, restructuring, liquidation or exit.
    for event_id, state in (
        ("receipt:aaa:bad-distress", "DISTRESSED"),
        ("receipt:aaa:bad-reorg", "RESTRUCTURING"),
        ("receipt:aaa:bad-liquidate", "LIQUIDATING"),
        ("receipt:aaa:bad-exit", "EXITED"),
    ):
        with pytest.raises(company_facts.InvalidCompanyFactEvidenceError):
            trusted_fact(
                event_id=event_id,
                source_type=SOURCE_PAYMENT_RECEIPT,
                state=state,
                occurred_at=_t(1),
            )

    # A default cannot be cured directly by a receipt; it must go through a
    # confirmed restructuring (old debt is not erased by the transition).
    with pytest.raises(companies.InvalidCompanyTransitionError):
        trusted_fact(
            event_id="receipt:aaa:bad-cure",
            source_type=SOURCE_PAYMENT_RECEIPT,
            state="OPERATING",
            occurred_at=_t(1),
        )

    trusted_fact(
        event_id="world:aaa:reorg-plan",
        state="RESTRUCTURING",
        occurred_at=_t(2),
        reason="Court approved restructuring plan",
    )
    assert current_company("AAA")["state"] == "RESTRUCTURING"
    assert [f["state"] for f in company_facts.list_company_facts("AAA")] == [
        "DEFAULTED",
        "RESTRUCTURING",
    ]

    trusted_fact(
        event_id="world:aaa:reorg-done",
        state="OPERATING",
        occurred_at=_t(3),
        reason="Restructuring completed; prior default remains in history",
    )
    assert current_company("AAA")["state"] == "OPERATING"
    assert [f["state"] for f in company_facts.list_company_facts("AAA")] == [
        "DEFAULTED",
        "RESTRUCTURING",
        "OPERATING",
    ]
    # Historic debt evidence still exists; nothing deleted it.
    assert current_company("AAA")["event_id"] == "world:aaa:reorg-done"


def test_distress_can_be_rescued_only_by_explicit_fact_and_illegal_transitions_fail(
    company_db, trusted_fact
):
    trusted_fact(event_id="world:aaa:distress", state="DISTRESSED", occurred_at=_t(0))
    assert current_company("AAA")["state"] == "DISTRESSED"

    # Passing time or paying one coupon does not automatically rescue a
    # distressed issuer; a paid receipt alone cannot declare recovery either.
    assert current_company("AAA")["state"] == "DISTRESSED"
    with pytest.raises(company_facts.InvalidCompanyFactEvidenceError):
        trusted_fact(
            event_id="receipt:aaa:cure-attempt",
            source_type=SOURCE_PAYMENT_RECEIPT,
            state="OPERATING",
            occurred_at=_t(1),
            reason="One coupon paid; receipt alone cannot declare rescue",
        )
    assert current_company("AAA")["state"] == "DISTRESSED"

    # A rescue/cure is an explicit confirmed world event, not a threshold or a
    # scheduled automatic rescue.
    cure = trusted_fact(
        event_id="world:aaa:rescue",
        state="OPERATING",
        occurred_at=_t(2),
        reason="Confirmed rescue financing and cure",
    )
    assert cure.applied is True
    assert current_company("AAA")["state"] == "OPERATING"

    # Liquidation is not reversible into operating; exit is terminal.
    trusted_fact(event_id="world:aaa:liquidate", state="LIQUIDATING", occurred_at=_t(3))
    with pytest.raises(companies.InvalidCompanyTransitionError):
        trusted_fact(event_id="world:aaa:liquidate-cancel", state="OPERATING", occurred_at=_t(4))
    assert current_company("AAA")["state"] == "LIQUIDATING"
    trusted_fact(event_id="world:aaa:exit", state="EXITED", occurred_at=_t(5))
    assert current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"


def test_untrusted_sources_cannot_write_company_state(company_db):
    before_history = companies.list_company_history("AAA")
    for source_type in (
        "NEWS_TEXT",
        "TRADE_DIRECTION",
        "LLM_GUESS",
        "PLAYER_DEFAULT",
        "RUMOUR",
        "MARKET_QUOTE",
        "news.broadcasted",
    ):
        with pytest.raises(company_facts.UntrustedCompanyFactError):
            record_company_fact(
                event_id=f"untrusted:{source_type}",
                source_type=source_type,
                company_id="issuer:AAA",
                symbol="AAA",
                state="DEFAULTED",
                occurred_at=_t(0),
                reason="News text or an inference claimed a default",
                now=_t(1),
            )
    assert current_company("AAA")["state"] == "OPERATING"
    assert companies.list_company_history("AAA") == before_history
    assert companies.list_company_fact_rows("AAA") == []


def test_fact_must_match_registered_company_binding(company_db, trusted_fact):
    with pytest.raises(company_facts.CompanyFactBindingError):
        trusted_fact(
            event_id="receipt:wrong-binding",
            source_type=SOURCE_PAYMENT_RECEIPT,
            company_id="issuer:BBB",
            symbol="AAA",
            state="DEFAULTED",
        )
    with pytest.raises(companies.CompanyNotFoundError):
        trusted_fact(
            event_id="receipt:unknown-issuer",
            source_type=SOURCE_PAYMENT_RECEIPT,
            company_id="issuer:ZZZ",
            symbol="ZZZ",
            state="DEFAULTED",
        )
    # Malformed binding/evidence/time inputs fail before any write.
    with pytest.raises(company_facts.CompanyFactValidationError):
        record_company_fact(
            event_id="receipt:bad-evidence",
            source_type=SOURCE_PAYMENT_RECEIPT,
            company_id="issuer:AAA",
            symbol="AAA",
            state="DEFAULTED",
            occurred_at=NOW,
            reason="bad evidence",
            evidence=["not", "a", "mapping"],  # type: ignore[arg-type]
            now=NOW,
        )
    with pytest.raises(company_facts.CompanyFactValidationError):
        record_company_fact(
            event_id="receipt:naive-time",
            source_type=SOURCE_PAYMENT_RECEIPT,
            company_id="issuer:AAA",
            symbol="AAA",
            state="DEFAULTED",
            occurred_at=datetime(2026, 1, 2, 12, 0),
            reason="naive time",
            now=NOW,
        )
    assert current_company("AAA")["state"] == "OPERATING"
    assert current_company("BBB")["state"] == "OPERATING"
    assert companies.list_company_fact_rows("AAA") == []


# --- Idempotency, semantic timestamps and late facts ------------------------------


def test_same_fact_replays_once_and_changed_semantics_are_rejected(company_db, trusted_fact):
    base = dict(
        event_id="world:aaa:1",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="DISTRESSED",
        occurred_at=_t(10),
        reason="Confirmed distress",
        evidence={"source_note": "verified"},
        now=_t(11),
    )
    first = trusted_fact(**base)
    assert first.applied is True and first.idempotent is False
    history_before = companies.list_company_history("AAA")

    # Retry with a later recording time is the same fact; the original
    # recorded_at is retained and no second state row appears.
    retry = trusted_fact(**{**base, "now": _t(30)})
    assert retry.idempotent is True
    assert retry.applied is False
    assert retry.outcome == companies.FACT_OUTCOME_APPLIED
    assert retry.current_state == "DISTRESSED"
    assert retry.fact["recorded_at"] == _t(11).isoformat()
    assert len(companies.list_company_fact_rows("AAA")) == 1
    assert companies.list_company_history("AAA") == history_before

    # occurred_at is a semantic field; so are state, reason, source, binding
    # and evidence.  Changing any of them under the same event ID is rejected.
    for overrides in (
        {"occurred_at": _t(12)},
        {"state": "DEFAULTED"},
        {"reason": "different reason"},
        {"source_type": SOURCE_PAYMENT_RECEIPT},
        {"company_id": "issuer:BBB"},
        {"evidence": {"source_note": "tampered"}},
    ):
        with pytest.raises(company_facts.CompanyFactConflictError):
            trusted_fact(**{**base, **overrides})
        assert current_company("AAA")["state"] == "DISTRESSED"
        assert len(companies.list_company_fact_rows("AAA")) == 1
        assert companies.list_company_history("AAA") == history_before

    # A later state does not make an old fact replay re-apply.
    trusted_fact(
        event_id="world:aaa:2",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        state="DEFAULTED",
        occurred_at=_t(20),
        now=_t(21),
    )
    old_retry = trusted_fact(**{**base, "now": _t(40)})
    assert old_retry.idempotent is True
    assert old_retry.applied is False
    assert old_retry.current_state == "DEFAULTED"
    assert [h["state"] for h in companies.list_company_history("AAA")] == [
        "OPERATING",
        "DISTRESSED",
        "DEFAULTED",
    ]


def test_same_state_confirmation_records_evidence_without_duplicate_history(
    company_db, trusted_fact
):
    history_before = companies.list_company_history("AAA")
    result = trusted_fact(
        event_id="receipt:aaa:paid-1",
        source_type=SOURCE_PAYMENT_RECEIPT,
        state="OPERATING",
        occurred_at=_t(0),
        reason="Scheduled payment honored",
        evidence={"obligation_id": "bond:AAA:2026-01", "paid": True},
    )
    assert result.outcome == companies.FACT_OUTCOME_CONFIRMED
    assert result.applied is False
    assert result.current_state == "OPERATING"
    assert companies.list_company_history("AAA") == history_before
    assert len(companies.list_company_fact_rows("AAA")) == 1


def test_late_fact_keeps_occurrence_and_never_replaces_newer_state(company_db, trusted_fact):
    newer = trusted_fact(
        event_id="world:aaa:newer",
        state="DISTRESSED",
        occurred_at=_t(10),
        now=_t(10),
    )
    assert newer.applied is True

    late = trusted_fact(
        event_id="world:aaa:older",
        state="DEFAULTED",
        occurred_at=_t(5),
        now=_t(20),
        reason="Late confirmed default",
    )
    assert late.outcome == companies.FACT_OUTCOME_LATE
    assert late.applied is False
    assert late.current_state == "DISTRESSED"
    assert current_company("AAA")["state"] == "DISTRESSED"
    assert [h["state"] for h in companies.list_company_history("AAA")] == [
        "OPERATING",
        "DISTRESSED",
    ]

    facts = company_facts.list_company_facts("AAA")
    assert [f["event_id"] for f in facts] == ["world:aaa:older", "world:aaa:newer"]
    assert facts[0]["occurred_at"] == _t(5).isoformat()
    assert facts[0]["recorded_at"] == _t(20).isoformat()
    assert facts[0]["outcome"] == companies.FACT_OUTCOME_LATE

    # Replay of the late fact is idempotent, not a second evidence row.
    retry = trusted_fact(
        event_id="world:aaa:older",
        state="DEFAULTED",
        occurred_at=_t(5),
        now=_t(30),
        reason="Late confirmed default",
    )
    assert retry.idempotent is True
    assert retry.applied is False
    assert len(companies.list_company_fact_rows("AAA")) == 2

    # Logical timeline vs knowledge cutoff are both queryable.
    assert [f["event_id"] for f in company_facts.list_company_facts("AAA", as_of=_t(6))] == [
        "world:aaa:older"
    ]
    assert [
        f["event_id"] for f in company_facts.list_company_facts("AAA", known_by=_t(15))
    ] == ["world:aaa:newer"]
    assert company_facts.get_company_state_at("AAA", as_of=_t(15))["state"] == "DISTRESSED"
    assert company_facts.get_company_state_at("AAA", as_of=_t(25))["state"] == "DISTRESSED"


def test_legacy_record_state_also_rejects_late_timestamp_and_illegal_transition(company_db):
    assert companies.record_state(
        symbol="AAA", state="DEFAULTED", event_id="legacy:1", reason="legacy default", now=_t(10)
    ) is True

    with pytest.raises(companies.LateCompanyEventError):
        companies.record_state(
            symbol="AAA",
            state="OPERATING",
            event_id="legacy:late",
            reason="old operating report",
            now=_t(5),
        )
    with pytest.raises(companies.InvalidCompanyTransitionError):
        companies.record_state(
            symbol="AAA",
            state="OPERATING",
            event_id="legacy:bad-transition",
            reason="premature recovery",
            now=_t(11),
        )
    assert current_company("AAA")["state"] == "DEFAULTED"

    # The timestamp is semantic: same explicit event ID with another time is a
    # conflict, not an idempotent retry.
    assert companies.record_state(
        symbol="AAA", state="RESTRUCTURING", event_id="legacy:same", reason="plan", now=_t(12)
    ) is True
    with pytest.raises(companies.CompanyEventConflictError):
        companies.record_state(
            symbol="AAA", state="RESTRUCTURING", event_id="legacy:same", reason="plan", now=_t(13)
        )
    assert companies.record_state(
        symbol="AAA", state="RESTRUCTURING", event_id="legacy:same", reason="plan", now=_t(12)
    ) is False
    assert current_company("AAA")["state"] == "RESTRUCTURING"


def test_legacy_record_state_cannot_reuse_a_fact_event_id(company_db, trusted_fact):
    confirmation = trusted_fact(
        event_id="receipt:aaa:paid-1",
        source_type=SOURCE_PAYMENT_RECEIPT,
        state="OPERATING",
        occurred_at=_t(0),
    )
    assert confirmation.outcome == companies.FACT_OUTCOME_CONFIRMED
    assert confirmation.applied is False

    with pytest.raises(companies.CompanyEventConflictError):
        companies.record_state(
            symbol="AAA",
            state="DISTRESSED",
            event_id="receipt:aaa:paid-1",
            reason="legacy caller reusing a confirmed fact ID",
            now=_t(1),
        )
    assert current_company("AAA")["state"] == "OPERATING"
    assert [f["event_id"] for f in company_facts.list_company_facts("AAA")] == [
        "receipt:aaa:paid-1"
    ]


# --- Exit terminality and restart/reinit ------------------------------------------


def test_exited_is_terminal_and_late_evidence_does_not_reopen(company_db, trusted_fact):
    exit_result = trusted_fact(
        event_id="world:aaa:exit",
        state="EXITED",
        occurred_at=_t(10),
        now=_t(11),
        reason="Confirmed delisting and liquidation",
    )
    assert exit_result.applied is True
    assert current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"

    # An old fact arriving after exit is retained with its original occurrence
    # time as late evidence, but cannot reopen or roll back the issuer.
    old = trusted_fact(
        event_id="world:aaa:old-distress",
        state="DISTRESSED",
        occurred_at=_t(5),
        now=_t(20),
        reason="Old distress report arriving late",
    )
    assert old.outcome == companies.FACT_OUTCOME_LATE
    assert old.applied is False
    assert old.current_state == "EXITED"
    assert current_company("AAA")["state"] == "EXITED"

    # New facts after exit are rejected, not silently accepted.
    for event_id, state in (
        ("world:aaa:reopen", "OPERATING"),
        ("world:aaa:reorg-after-exit", "RESTRUCTURING"),
        ("world:aaa:another-exit", "EXITED"),
    ):
        with pytest.raises(companies.CompanyAlreadyExitedError):
            trusted_fact(event_id=event_id, state=state, occurred_at=_t(12), now=_t(21))

    # Retrying the original exit fact remains idempotent.
    retry = trusted_fact(
        event_id="world:aaa:exit",
        state="EXITED",
        occurred_at=_t(10),
        now=_t(22),
        reason="Confirmed delisting and liquidation",
    )
    assert retry.idempotent is True
    assert retry.applied is False
    assert retry.current_state == "EXITED"

    assert [h["state"] for h in companies.list_company_history("AAA")] == [
        "OPERATING",
        "EXITED",
    ]
    assert [f["event_id"] for f in company_facts.list_company_facts("AAA")] == [
        "world:aaa:old-distress",
        "world:aaa:exit",
    ]


def test_facts_state_and_exit_survive_restart_and_reinitialization(company_db, trusted_fact):
    room_id = company_db
    trusted_fact(event_id="world:aaa:1", state="DISTRESSED", occurred_at=_t(1), now=_t(1))
    trusted_fact(
        event_id="world:aaa:late",
        state="OPERATING",
        occurred_at=_t(0),
        now=_t(2),
    )
    trusted_fact(event_id="world:aaa:exit", state="EXITED", occurred_at=_t(3), now=_t(3))

    db.close_connection(room_id)
    # Reconnect to the same on-disk room DB and run startup schema setup again.
    init_company_schema()

    assert current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"
    assert [h["state"] for h in companies.list_company_history("AAA")] == [
        "OPERATING",
        "DISTRESSED",
        "EXITED",
    ]
    assert [f["event_id"] for f in company_facts.list_company_facts("AAA")] == [
        "world:aaa:late",
        "world:aaa:1",
        "world:aaa:exit",
    ]

    # Idempotency and exit protection survive the reopen.
    retry = trusted_fact(
        event_id="world:aaa:1", state="DISTRESSED", occurred_at=_t(1), now=_t(9)
    )
    assert retry.idempotent is True
    assert retry.current_state == "EXITED"
    with pytest.raises(companies.CompanyAlreadyExitedError):
        trusted_fact(
            event_id="world:aaa:reopen-after-restart",
            state="OPERATING",
            occurred_at=_t(4),
            now=_t(9),
        )
    upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
    assert get_security("AAA").status == "HALTED"

    history_count = len(companies.list_company_history("AAA"))
    init_company_schema()
    init_company_schema()
    assert current_company("AAA")["state"] == "EXITED"
    assert len(companies.list_company_history("AAA")) == history_count
    assert len(companies.list_company_fact_rows("AAA")) == 3
    assert get_security("AAA").status == "HALTED"


def test_securities_only_legacy_database_initializes_and_repeated_init_is_idempotent(
    room, trusted_fact
):
    conn = db.get_connection()
    with conn:
        _create_securities_table(conn)
        conn.execute(
            "INSERT INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('OLDCO', 'TECH', 'TRADABLE', 10.0)"
        )
        conn.execute(
            "INSERT INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('HALTCO', 'TECH', 'HALTED', 5.0)"
        )

    init_company_schema()
    assert current_company("OLDCO")["state"] == "OPERATING"
    assert current_company("OLDCO")["company_id"] == "issuer:OLDCO"
    # A pre-existing trading halt does not announce insolvency.
    assert current_company("HALTCO")["state"] == "OPERATING"
    assert get_security("HALTCO").status == "HALTED"

    # A trusted fact can bind to the backfilled issuer identity.
    default_result = trusted_fact(
        event_id="receipt:oldco:1",
        source_type=SOURCE_PAYMENT_RECEIPT,
        symbol="OLDCO",
        company_id="issuer:OLDCO",
        state="DEFAULTED",
        occurred_at=_t(0),
        now=_t(1),
    )
    assert default_result.applied is True
    exit_result = trusted_fact(
        event_id="world:oldco:exit",
        symbol="OLDCO",
        company_id="issuer:OLDCO",
        state="EXITED",
        occurred_at=_t(2),
        now=_t(2),
    )
    assert exit_result.applied is True
    assert get_security("OLDCO").status == "HALTED"
    history_count = len(companies.list_company_history("OLDCO"))

    init_company_schema()
    init_company_schema()
    assert current_company("OLDCO")["state"] == "EXITED"
    assert len(companies.list_company_history("OLDCO")) == history_count
    assert len(companies.list_company_fact_rows("OLDCO")) == 2
    assert get_security("OLDCO").status == "HALTED"

    # Trigger backstop remains effective after re-initialization.
    conn = db.get_connection()
    with conn:
        conn.execute("UPDATE securities SET status='TRADABLE' WHERE symbol='OLDCO'")
    assert get_security("OLDCO").status == "HALTED"


def test_runtime_new_symbol_and_reused_exited_code_do_not_reopen(company_db, trusted_fact):
    upsert_security(symbol="NEWCO", sector="ENERGY", status="TRADABLE", seed_price=30.0)
    assert current_company("NEWCO")["state"] == "OPERATING"
    assert current_company("NEWCO")["company_id"] == "issuer:NEWCO"
    new_result = trusted_fact(
        event_id="world:newco:1",
        symbol="NEWCO",
        company_id="issuer:NEWCO",
        state="DISTRESSED",
        occurred_at=_t(0),
        now=_t(1),
    )
    assert new_result.applied is True
    assert current_company("NEWCO")["state"] == "DISTRESSED"

    trusted_fact(event_id="world:aaa:exit", state="EXITED", occurred_at=_t(1), now=_t(1))
    history_before = len(companies.list_company_history("AAA"))

    # Simulate a delisting followed by a new listing reusing the same code.
    conn = db.get_connection()
    with conn:
        conn.execute("DELETE FROM securities WHERE symbol='AAA'")
        conn.execute(
            "INSERT INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('AAA', 'TECH', 'TRADABLE', 10.0)"
        )
    assert get_security("AAA").status == "HALTED"
    assert current_company("AAA")["state"] == "EXITED"
    assert len(companies.list_company_history("AAA")) == history_before

    # Neither the old binding nor a would-be new issuer identity may reopen it.
    with pytest.raises(companies.CompanyAlreadyExitedError):
        trusted_fact(
            event_id="world:aaa:reopen",
            company_id="issuer:AAA",
            state="OPERATING",
            occurred_at=_t(2),
            now=_t(2),
        )
    with pytest.raises(company_facts.CompanyFactBindingError):
        trusted_fact(
            event_id="world:aaa:new-issuer",
            company_id="issuer:AAA:2",
            state="OPERATING",
            occurred_at=_t(2),
            now=_t(2),
        )
    assert current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"


def test_pool_reload_keeps_exited_code_halted_and_registers_new_symbols(
    company_db, trusted_fact, tmp_path, monkeypatch
):
    trusted_fact(event_id="world:aaa:exit", state="EXITED", occurred_at=_t(0), now=_t(0))
    history_before = len(companies.list_company_history("AAA"))

    pool_path = tmp_path / "securities_pool.json"
    pool_path.write_text(
        json.dumps(
            {
                "symbols": [
                    {"symbol": "AAA", "sector": "TECH", "status": "TRADABLE", "seed_price": 10.0},
                    {"symbol": "POOLCO", "sector": "ENERGY", "status": "TRADABLE", "seed_price": 30.0},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("IF_SECURITIES_POOL_JSON", str(pool_path))
    load_securities_pool_from_env()
    # Simulate startup re-running schema initialization after pool reload.
    init_company_schema()

    assert get_security("AAA").status == "HALTED"
    assert current_company("AAA")["state"] == "EXITED"
    assert len(companies.list_company_history("AAA")) == history_before
    assert get_security("POOLCO").status == "TRADABLE"
    assert current_company("POOLCO")["state"] == "OPERATING"
    assert current_company("POOLCO")["company_id"] == "issuer:POOLCO"


def test_full_schema_restart_with_pool_reload_keeps_exited_issuer_halted(
    company_db, trusted_fact, tmp_path, monkeypatch
):
    from ifrontier.infra.sqlite.schema import init_schema

    trusted_fact(event_id="world:aaa:exit", state="EXITED", occurred_at=_t(0), now=_t(0))
    history_before = len(companies.list_company_history("AAA"))

    pool_path = tmp_path / "full_restart_pool.json"
    pool_path.write_text(
        json.dumps(
            {
                "symbols": [
                    {"symbol": "AAA", "sector": "TECH", "status": "TRADABLE", "seed_price": 10.0},
                    {"symbol": "POOLCO", "sector": "ENERGY", "status": "TRADABLE", "seed_price": 30.0},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("IF_SECURITIES_POOL_JSON", str(pool_path))

    # Simulate a full process restart: schema setup + pool reload.
    init_schema()

    assert get_security("AAA").status == "HALTED"
    assert current_company("AAA")["state"] == "EXITED"
    assert len(companies.list_company_history("AAA")) == history_before
    assert get_security("POOLCO").status == "TRADABLE"
    assert current_company("POOLCO")["state"] == "OPERATING"


def test_startup_repairs_legacy_exited_issuer_with_tradable_status(room):
    conn = db.get_connection()
    with conn:
        _create_securities_table(conn)
        conn.execute(
            "INSERT INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('OLDCO', 'TECH', 'TRADABLE', 10.0)"
        )
        # Legacy database: history says EXITED, but the trading row was left
        # TRADABLE before the protection trigger existed.
        conn.execute("""
            CREATE TABLE company_history (
                seq INTEGER PRIMARY KEY,
                event_id TEXT UNIQUE NOT NULL,
                company_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                state TEXT NOT NULL,
                reason TEXT NOT NULL,
                occurred_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO company_history(event_id, company_id, symbol, state, reason, occurred_at) "
            "VALUES ('listing:OLDCO', 'issuer:OLDCO', 'OLDCO', 'OPERATING', "
            "'Initial listing', '2025-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO company_history(event_id, company_id, symbol, state, reason, occurred_at) "
            "VALUES ('legacy:exit', 'issuer:OLDCO', 'OLDCO', 'EXITED', "
            "'Legacy exit', '2025-02-01 00:00:00')"
        )

    init_company_schema()
    assert current_company("OLDCO")["state"] == "EXITED"
    assert get_security("OLDCO").status == "HALTED"

    # Re-initialization remains idempotent and the trigger still guards status.
    history_count = len(companies.list_company_history("OLDCO"))
    init_company_schema()
    conn = db.get_connection()
    with conn:
        conn.execute("UPDATE securities SET status='TRADABLE' WHERE symbol='OLDCO'")
    assert get_security("OLDCO").status == "HALTED"
    assert current_company("OLDCO")["state"] == "EXITED"
    assert len(companies.list_company_history("OLDCO")) == history_count


def test_exit_guard_helper_is_available_for_api_layers(company_db, trusted_fact):
    # The trigger is a silent database backstop.  API/trading-status writers
    # must call this guard before updating so a denied reopen is not reported
    # as success.  Wiring that guard into securities.py/api.py is an interface
    # change outside this task's write scope.
    companies.assert_issuer_not_exited("AAA")
    trusted_fact(event_id="world:aaa:exit", state="EXITED", occurred_at=_t(0), now=_t(0))
    with pytest.raises(companies.CompanyAlreadyExitedError):
        companies.assert_issuer_not_exited("AAA")
    with pytest.raises(companies.CompanyAlreadyExitedError):
        companies.assert_issuer_not_exited(" aaa ")


# --- Internal evidence vs approved public disclosures -----------------------------


def test_facts_are_internal_until_approved_and_public_history_respects_disclosed_at(
    company_db, trusted_fact
):
    trusted_fact(
        event_id="world:aaa:t1",
        state="DISTRESSED",
        occurred_at=_t(10),
        now=_t(10),
        reason="Confirmed distress",
    )
    trusted_fact(
        event_id="world:aaa:t2",
        state="EXITED",
        occurred_at=_t(20),
        now=_t(20),
        reason="Confirmed exit",
    )

    # Internal evidence exists, but nothing is public before approval.
    assert [f["event_id"] for f in company_facts.list_company_facts("AAA")] == [
        "world:aaa:t1",
        "world:aaa:t2",
    ]
    assert company_facts.list_public_disclosures("AAA", as_of=_t(30)) == []
    assert company_facts.get_company_state_at("AAA", as_of=_t(20), audience="public") is None
    assert [c["event_id"] for c in company_facts.list_disclosure_candidates("AAA")] == [
        "world:aaa:t1",
        "world:aaa:t2",
    ]

    first = company_facts.approve_company_disclosure(
        event_id="world:aaa:t1",
        approved_by="system:disclosure",
        disclosed_at=_t(10),
        public_reason="Issuer reports distress",
        now=_t(10),
    )
    assert first.idempotent is False

    pub_t10 = company_facts.list_public_disclosures("AAA", as_of=_t(10))
    assert [p["state"] for p in pub_t10] == ["DISTRESSED"]
    assert pub_t10[0]["reason"] == "Issuer reports distress"
    assert set(pub_t10[0]) == {
        "disclosure_id",
        "symbol",
        "state",
        "reason",
        "occurred_at",
        "disclosed_at",
    }
    public_blob = json.dumps(pub_t10, ensure_ascii=False)
    assert "world:aaa:t1" not in public_blob
    assert "issuer:AAA" not in public_blob
    assert "CONFIRMED_WORLD_EVENT" not in public_blob
    assert "approved_by" not in public_blob
    assert "recorded_at" not in public_blob

    company_facts.approve_company_disclosure(
        event_id="world:aaa:t2",
        approved_by="system:disclosure",
        disclosed_at=_t(20),
        public_reason="Trading halted after exit",
        now=_t(20),
    )

    # Yesterday's public record is never rewritten by today's exit.
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(5))] == []
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(10))] == [
        "DISTRESSED"
    ]
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(15))] == [
        "DISTRESSED"
    ]
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(20))] == [
        "DISTRESSED",
        "EXITED",
    ]
    assert company_facts.list_disclosure_candidates("AAA") == []

    # Internal and public state reconstruction use different entitlement sets.
    assert company_facts.get_company_state_at("AAA", as_of=_t(10))["state"] == "DISTRESSED"
    assert company_facts.get_company_state_at("AAA", as_of=_t(20))["state"] == "EXITED"
    assert (
        company_facts.get_company_state_at("AAA", as_of=_t(10), audience="public")["state"]
        == "DISTRESSED"
    )
    assert (
        company_facts.get_company_state_at("AAA", as_of=_t(15), audience="public")["state"]
        == "DISTRESSED"
    )
    assert company_facts.get_company_state_at("AAA", as_of=_t(5), audience="public") is None
    assert (
        company_facts.get_company_state_at("AAA", as_of=_t(20), audience="public")["state"]
        == "EXITED"
    )

    ready = company_facts.list_publication_ready_disclosures(as_of=_t(20))
    assert [r["state"] for r in ready] == ["DISTRESSED", "EXITED"]
    assert all("approved_by" not in r and "event_id" not in r for r in ready)


def test_late_fact_disclosed_later_cannot_rewrite_earlier_public_history(
    company_db, trusted_fact
):
    trusted_fact(
        event_id="world:aaa:t2",
        state="DISTRESSED",
        occurred_at=_t(20),
        now=_t(20),
        reason="Confirmed distress",
    )
    company_facts.approve_company_disclosure(
        event_id="world:aaa:t2",
        approved_by="system:disclosure",
        disclosed_at=_t(20),
        now=_t(20),
    )

    # A fact about an earlier logical time arrives late (recorded at t30) and is
    # approved for disclosure only at t30.
    late = trusted_fact(
        event_id="world:aaa:t1-late",
        state="DEFAULTED",
        occurred_at=_t(10),
        now=_t(30),
        reason="Earlier default confirmed late",
    )
    assert late.outcome == companies.FACT_OUTCOME_LATE
    assert current_company("AAA")["state"] == "DISTRESSED"
    company_facts.approve_company_disclosure(
        event_id="world:aaa:t1-late",
        approved_by="system:disclosure",
        disclosed_at=_t(30),
        public_reason="Correction: earlier default confirmed",
        now=_t(30),
    )

    # The public record as of t20 (already published) is unchanged.
    assert [p["state"] for p in company_facts.list_public_disclosures("AAA", as_of=_t(20))] == [
        "DISTRESSED"
    ]
    # As of t30 the correction is visible, with its original occurrence time and
    # later disclosure time; the newest public state remains the t20 distress.
    pub_t30 = company_facts.list_public_disclosures("AAA", as_of=_t(30))
    assert [(p["state"], p["occurred_at"], p["disclosed_at"]) for p in pub_t30] == [
        ("DISTRESSED", _t(20).isoformat(), _t(20).isoformat()),
        ("DEFAULTED", _t(10).isoformat(), _t(30).isoformat()),
    ]
    assert company_facts.get_company_state_at("AAA", as_of=_t(20), audience="public")["state"] == "DISTRESSED"
    assert company_facts.get_company_state_at("AAA", as_of=_t(30), audience="public")["state"] == "DISTRESSED"

    # Internal history keeps both logical occurrences; knowledge cutoffs differ.
    assert [f["event_id"] for f in company_facts.list_company_facts("AAA")] == [
        "world:aaa:t1-late",
        "world:aaa:t2",
    ]
    assert [
        f["event_id"]
        for f in company_facts.list_company_facts("AAA", known_by=_t(20))
    ] == ["world:aaa:t2"]
    assert company_facts.get_company_state_at("AAA", as_of=_t(20))["state"] == "DISTRESSED"


def test_disclosure_approval_is_idempotent_and_rejects_changed_semantics(
    company_db, trusted_fact
):
    trusted_fact(event_id="world:aaa:1", state="DISTRESSED", occurred_at=_t(10), now=_t(10))
    assert companies.list_company_disclosure_rows("AAA") == []

    first = company_facts.approve_company_disclosure(
        event_id="world:aaa:1",
        approved_by="system:disclosure",
        disclosed_at=_t(10),
        now=_t(11),
    )
    assert first.idempotent is False
    retry = company_facts.approve_company_disclosure(
        event_id="world:aaa:1",
        approved_by="system:disclosure",
        disclosed_at=_t(10),
        now=_t(12),
    )
    assert retry.idempotent is True
    assert retry.disclosure["disclosure_id"] == first.disclosure["disclosure_id"]
    assert len(companies.list_company_disclosure_rows("AAA")) == 1

    with pytest.raises(company_facts.CompanyFactConflictError):
        company_facts.approve_company_disclosure(
            event_id="world:aaa:1",
            approved_by="system:disclosure",
            disclosed_at=_t(11),
            now=_t(12),
        )
    with pytest.raises(company_facts.CompanyFactConflictError):
        company_facts.approve_company_disclosure(
            event_id="world:aaa:1",
            approved_by="system:disclosure",
            disclosed_at=_t(10),
            public_reason="Changed wording",
            now=_t(12),
        )
    with pytest.raises(company_facts.CompanyFactConflictError):
        company_facts.approve_company_disclosure(
            event_id="world:aaa:1",
            approved_by="system:other",
            disclosed_at=_t(10),
            now=_t(12),
        )
    with pytest.raises(companies.CompanyNotFoundError):
        company_facts.approve_company_disclosure(
            event_id="world:missing",
            approved_by="system:disclosure",
            disclosed_at=_t(10),
            now=_t(11),
        )
    with pytest.raises(company_facts.CompanyFactValidationError):
        company_facts.approve_company_disclosure(
            event_id="world:aaa:1",
            approved_by="system:disclosure",
            disclosed_at=_t(5),
            now=_t(11),
        )
    assert len(companies.list_company_disclosure_rows("AAA")) == 1


# --- Concurrent replay ------------------------------------------------------------


def test_concurrent_replay_of_same_fact_applies_once(company_db):
    room_id = company_db
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]
    errors: list[BaseException | None] = [None, None]
    kwargs = dict(
        event_id="world:aaa:concurrent",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        company_id="issuer:AAA",
        symbol="AAA",
        state="DISTRESSED",
        occurred_at=_t(10),
        reason="Concurrent confirmed fact",
        now=_t(11),
    )

    def worker(index: int) -> None:
        db.room_id_var.set(room_id)
        try:
            barrier.wait(timeout=10)
            results[index] = record_company_fact(**kwargs)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors[index] = exc
        finally:
            db.close_connection(room_id)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == [None, None], errors
    outcomes = [r for r in results if r is not None]
    assert len(outcomes) == 2
    assert sorted(bool(r.applied) for r in outcomes) == [False, True]  # type: ignore[attr-defined]
    assert sorted(bool(r.idempotent) for r in outcomes) == [False, True]  # type: ignore[attr-defined]
    assert [h["state"] for h in companies.list_company_history("AAA")] == [
        "OPERATING",
        "DISTRESSED",
    ]
    assert len(companies.list_company_fact_rows("AAA")) == 1
