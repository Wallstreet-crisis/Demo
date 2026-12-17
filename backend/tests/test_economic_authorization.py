"""P0 economic authorization: every outgoing contract leg needs a signed controller.

Design 15 §3 "经济授权": every economic debit leg (CASH / EQUITY / RIGHT, both
top-level ``terms.transfers`` and each rule's ``actions.transfers``) must trace
to the signature of the payer account's controller (``account_authority``):

* ``user:<name>``    -> ``user:<name>``
* ``project:<name>`` -> ``user:<name>`` (the project identity itself is not enough)
* ``external:*`` / self-held accounts -> the account identity itself

Authorization comes only from actual ``signed_parties``; merely creating the
contract, being a required-but-unsigned signer, being invited, or being an
arbitrary trigger caller never authorizes a debit.  The payer does not have to
be the creator or the trigger caller.

All tests use real isolated SQLite room databases under ``tmp_path``, the real
``ContractService`` / ledger / rights / event store, and the real blue-gold
scenario service.  No model, network or default player database is touched.
"""

from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta as room_meta_module
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite import rights as rights_db
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.contracts import (
    get_contract,
    save_contract_terms,
)
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import rights as rights_service
from ifrontier.services.bluegold import (
    BlueGoldScenarioService,
    DEFAULT_CUSTOMER_OFFER,
    LOAN_REPAYMENT,
    NEXT_DAY_INFLOW,
    PROJECT_ACCOUNTS,
    SELLER_ACCOUNT,
    credits,
)
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.contract_authority import (
    ContractDebitAuthorizationError,
    assert_terms_debits_authorized,
    is_controller_signed,
)
from ifrontier.services.rule_scheduler import ContractRuleScheduler


T0 = "2026-12-17T10:00:00+00:00"
D1 = "2026-12-16T09:00:00+00:00"
D2_12 = "2026-12-17T12:00:00+00:00"
D2_15 = "2026-12-17T15:00:00+00:00"
D3_12 = "2026-12-18T12:00:00+00:00"

INITIAL = 100_000.0
SEED_CASH = {
    "user:alice": INITIAL,
    "user:bob": INITIAL,
    "user:carol": INITIAL,
    "user:mallory": INITIAL,
    "user:victim": INITIAL,
    "project:atlas": INITIAL,
    "project:bravo": INITIAL,
    "external:seller": INITIAL,
    "external:payer": INITIAL,
    "user:issuer": 0.0,
}
CONTRACT_COLUMNS = (
    "contract_id, kind, title, terms_json, status, created_at, updated_at, "
    "parties_json, required_signers_json, participation_mode, has_rules, "
    "trigger_policy_json, rule_state_json, signed_parties_json, "
    "invited_parties_json, signed_at, signed_by, creator_id, invited_by, "
    "invited_at, status_changed_at, activated_at"
)


def _owner_type(account_id: str) -> str:
    if account_id.startswith("project:"):
        return "project"
    if account_id.startswith("external:"):
        return "external"
    return "user"


class _Env:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.monkeypatch = monkeypatch
        self.rooms: list[str] = []

    def new_room(self, *, seed_accounts: bool = True) -> str:
        rid = f"authz-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        schema.init_schema()
        self.rooms.append(rid)
        if seed_accounts:
            for account_id, cash in SEED_CASH.items():
                create_account(account_id, owner_type=_owner_type(account_id), initial_cash=float(cash))
        return rid

    def set_time(self, iso: str) -> None:
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

    @contextmanager
    def use(self, room: str):
        token = room_id_var.set(room)
        try:
            yield
        finally:
            room_id_var.reset(token)


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "authz-rooms"
    base.mkdir(parents=True, exist_ok=True)

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(sqlite_db, "_get_db_path", _db_path)
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", T0)
    for key in (
        "IF_GAME_EPOCH_UTC",
        "IF_SECONDS_PER_GAME_DAY",
        "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_TRADING_RATIO",
        "IF_CLOSING_BUFFER_RATIO",
        "IF_HOLIDAY_EVERY_DAYS",
        "IF_HOLIDAY_LENGTH_DAYS",
        "IF_GAME_TIME_PAUSED",
        "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)
    state = _Env(base, monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _transfer(
    from_account: str,
    to_account: str,
    quantity,
    *,
    asset_type: str = "CASH",
    symbol: str = "CASH",
) -> dict:
    return {
        "from": from_account,
        "to": to_account,
        "asset_type": asset_type,
        "symbol": symbol,
        "quantity": quantity,
    }


def _rule(rule_id: str, transfers: list[dict]) -> dict:
    return {
        "rule_id": rule_id,
        "schedule": {"type": "once"},
        "condition": True,
        "actions": {"transfers": transfers},
    }


def _create(
    service: ContractService,
    *,
    terms: dict,
    parties: list[str],
    required_signers: list[str],
    creator: str,
    kind: str = "CUSTOM",
    invited_parties: list[str] | None = None,
    trigger_policy: dict | None = None,
    title: str = "authorization case",
) -> str:
    return service.create_contract(
        kind=kind,
        title=title,
        terms=terms,
        parties=list(parties),
        required_signers=list(required_signers),
        invited_parties=list(invited_parties or []),
        actor_id=creator,
        trigger_policy=trigger_policy,
    )


def _sign(service: ContractService, contract_id: str, *signers: str) -> None:
    for signer in signers:
        service.sign_contract(contract_id=contract_id, signer=signer)


def _terms_with(leg: dict, entry: str) -> dict:
    if entry == "settle":
        return {"transfers": [leg]}
    return {"rules": [_rule("r1", [leg])]}


def _fingerprint() -> dict:
    """Full read-only state snapshot (ledger, rights, events, status, terms)."""
    conn = get_connection()
    out: dict[str, list[tuple[str, ...]]] = {}
    out["contracts"] = sorted(
        tuple(str(value) for value in tuple(row))
        for row in conn.execute(f"SELECT {CONTRACT_COLUMNS} FROM contracts").fetchall()
    )
    for table in (
        "accounts",
        "positions",
        "ledger_entries",
        "events",
        "rights",
        "right_events",
    ):
        out[table] = sorted(
            tuple(str(value) for value in tuple(row))
            for row in conn.execute(f"SELECT * FROM {table}").fetchall()
        )
    return out


def _asset_amount(account_id: str, asset_type: str, symbol: str) -> float:
    if asset_type == "CASH":
        return float(get_snapshot(account_id).cash)
    if asset_type == "EQUITY":
        return float(get_snapshot(account_id).positions.get(symbol, 0.0))
    row = rights_db.get_right_row(symbol)
    return 1.0 if row is not None and str(row["holder_id"]) == account_id else 0.0


def _seed_equity(account_ids: tuple[str, ...], symbol: str, quantity: float = 5.0) -> None:
    conn = get_connection()
    with conn:
        for account_id in account_ids:
            conn.execute(
                "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity",
                (account_id, symbol, float(quantity)),
            )


def _issue_right(holder_id: str, credential_id: str, *, at: str = T0) -> None:
    rights_service.issue_credential(
        credential_id=credential_id,
        kind="TRANSFERABLE_RIGHT",
        issuer_id="user:issuer",
        holder_id=holder_id,
        subject_id=f"slot:{credential_id}",
        event_id=f"issue:{credential_id}",
        expires_at=datetime.fromisoformat(at) + timedelta(days=2),
        now=at,
    )


def _count_events(contract_id: str, type_part: str = "") -> int:
    rows = get_connection().execute(
        "SELECT event_type FROM events WHERE contract_id = ?", (contract_id,)
    ).fetchall()
    return sum(1 for row in rows if type_part.lower() in str(row["event_type"]).lower())


def _ledger_rows_for(account_id: str) -> list[tuple[str, float]]:
    rows = get_connection().execute(
        "SELECT asset_type, delta FROM ledger_entries WHERE account_id = ?", (account_id,)
    ).fetchall()
    return [(str(row["asset_type"]), float(row["delta"])) for row in rows]


# ---------------------------------------------------------------------------
# 1. Old counterexample: an unsigned payer must not be charged
# ---------------------------------------------------------------------------


def test_counterexample_unsigned_payer_cannot_be_charged_by_others_signature(env):
    """Before this fix mallory could create/sign/activate/settle and debit victim.

    The old minimal reproduction moved 1000 from ``user:victim`` to
    ``user:mallory`` with only mallory's signature.  Now activation (and any
    direct settlement of legacy ACTIVE data) must fail with ValueError and
    leave balances, ledger, rights, events and status untouched.
    """
    room = env.new_room()
    env.set_time(T0)
    service = _service()

    cid = _create(
        service,
        title="victim exploit",
        terms={"transfers": [_transfer("user:victim", "user:mallory", 1000.0)]},
        parties=["user:victim", "user:mallory"],
        required_signers=["user:mallory"],
        creator="user:mallory",
    )
    _sign(service, cid, "user:mallory")
    record = get_contract(cid)
    assert record.status == "SIGNED"
    assert record.signed_parties == ["user:mallory"]
    assert "user:victim" not in record.signed_parties

    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=cid, actor_id="user:mallory")
    assert _fingerprint() == before
    assert get_contract(cid).status == "SIGNED"
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
    assert get_snapshot("user:mallory").cash == pytest.approx(INITIAL)
    assert _ledger_rows_for("user:victim") == []
    assert _count_events(cid, "activated") == 0


def test_signed_party_matching_normalizes_case_whitespace_and_user_prefix():
    """Existing case/prefix conventions still match the payer's controller."""
    assert is_controller_signed("user:alice", ["USER:ALICE"]) is True
    assert is_controller_signed("user:alice", ["  alice  "]) is True
    assert is_controller_signed("user:alice", ["user:alice "]) is True
    assert is_controller_signed("user:alice", ["user:bob"]) is False
    # project:<name> is controlled only by user:<name>.
    assert is_controller_signed("project:atlas", ["user:atlas"]) is True
    assert is_controller_signed("project:atlas", ["USER:ATLAS"]) is True
    assert is_controller_signed("project:atlas", ["atlas"]) is True
    assert is_controller_signed("project:atlas", ["project:atlas"]) is False
    assert is_controller_signed("project:atlas", ["user:alice"]) is False
    # external/self-held accounts require their own identity, never a user alias.
    assert is_controller_signed("external:seller", ["external:seller"]) is True
    assert is_controller_signed("external:seller", ["EXTERNAL:SELLER "]) is True
    assert is_controller_signed("external:seller", ["user:seller"]) is False
    assert is_controller_signed("external:seller", ["seller"]) is False
    # Empty/missing payers never authorize.
    assert is_controller_signed("", ["user:alice"]) is False
    assert is_controller_signed("user:alice", []) is False

    with pytest.raises(ContractDebitAuthorizationError):
        assert_terms_debits_authorized(
            {"transfers": [{"from": "project:atlas", "to": "user:alice", "quantity": 1}]},
            ["project:atlas"],
        )
    assert_terms_debits_authorized(
        {"transfers": [{"from": "project:atlas", "to": "user:alice", "quantity": 1}]},
        [" USER:Atlas "],
    )


# ---------------------------------------------------------------------------
# 2. Signed payer != creator/trigger is allowed; multi-party and third party
# ---------------------------------------------------------------------------


def test_signed_payers_with_other_creator_and_trigger_settle(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()

    cid = _create(
        service,
        title="multi-party signed payers",
        terms={
            "transfers": [
                _transfer("user:bob", "user:alice", 500.0),
                _transfer("user:carol", "user:alice", 300.0),
            ]
        },
        parties=["user:alice", "user:bob", "user:carol"],
        required_signers=["user:alice", "user:bob", "user:carol"],
        creator="user:alice",
    )
    _sign(service, cid, "user:alice", "user:bob", "user:carol")
    service.activate_contract(contract_id=cid, actor_id="user:alice")
    # Triggered by bob (a payer), created by alice, both payers signed.
    service.settle_contract(contract_id=cid, actor_id="user:bob")

    assert get_snapshot("user:alice").cash == pytest.approx(INITIAL + 800.0)
    assert get_snapshot("user:bob").cash == pytest.approx(INITIAL - 500.0)
    assert get_snapshot("user:carol").cash == pytest.approx(INITIAL - 300.0)
    assert get_contract(cid).status == "SETTLED"


def test_invited_third_party_payer_with_own_signature_is_allowed(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()

    # Creator alice and trigger bob are not the payer.  Carol is only an
    # invited party; after signing herself she lawfully funds the payment.
    cid = _create(
        service,
        title="third-party payer",
        terms={"transfers": [_transfer("user:carol", "user:alice", 400.0)]},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        invited_parties=["user:carol"],
        creator="user:alice",
    )
    _sign(service, cid, "user:alice", "user:bob")
    assert get_contract(cid).status == "SIGNED"
    _sign(service, cid, "user:carol")
    assert "user:carol" in get_contract(cid).signed_parties

    service.activate_contract(contract_id=cid, actor_id="user:alice")
    service.settle_contract(contract_id=cid, actor_id="user:bob")
    assert get_snapshot("user:carol").cash == pytest.approx(INITIAL - 400.0)
    assert get_snapshot("user:alice").cash == pytest.approx(INITIAL + 400.0)


# ---------------------------------------------------------------------------
# 3. Project account: user:<name> controller must sign, project:<name> alone is not enough
# ---------------------------------------------------------------------------


def test_project_account_debit_requires_user_controller_signature(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()

    # project:atlas and the recipient sign, but the controller user:atlas has not.
    bad = _create(
        service,
        title="project signed by project only",
        terms={"transfers": [_transfer("project:atlas", "user:alice", 500.0)]},
        parties=["project:atlas", "user:alice"],
        required_signers=["project:atlas", "user:alice"],
        creator="user:alice",
    )
    _sign(service, bad, "project:atlas", "user:alice")
    bad_record = get_contract(bad)
    assert bad_record.status == "SIGNED"
    assert "project:atlas" in bad_record.signed_parties
    assert "user:atlas" not in bad_record.signed_parties

    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=bad, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(bad).status == "SIGNED"
    assert get_snapshot("project:atlas").cash == pytest.approx(INITIAL)

    # With the controller user:atlas signature the project account may pay.
    good = _create(
        service,
        title="project controller signed",
        terms={"transfers": [_transfer("project:atlas", "user:alice", 500.0)]},
        parties=["project:atlas", "user:atlas", "user:alice"],
        required_signers=["user:atlas", "user:alice"],
        creator="user:alice",
    )
    _sign(service, good, "user:atlas", "user:alice")
    service.activate_contract(contract_id=good, actor_id="user:alice")
    service.settle_contract(contract_id=good, actor_id="user:alice")
    assert get_snapshot("project:atlas").cash == pytest.approx(INITIAL - 500.0)
    assert get_snapshot("user:alice").cash == pytest.approx(INITIAL + 500.0)
    assert get_contract(good).status == "SETTLED"


def test_project_held_right_transfer_requires_user_controller(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    _issue_right("project:atlas", "right:projectslot")

    terms = {
        "transfers": [
            _transfer("project:atlas", "user:alice", 1.0, asset_type="RIGHT", symbol="right:projectslot")
        ]
    }
    cid = _create(
        service,
        title="project-held right",
        terms=terms,
        parties=["project:atlas", "user:atlas", "user:alice"],
        required_signers=["project:atlas", "user:alice"],
        creator="user:alice",
    )
    # project:atlas signing as the holder identity does not authorize the debit.
    _sign(service, cid, "project:atlas", "user:alice")
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=cid, actor_id="user:alice")
    assert _fingerprint() == before
    assert _asset_amount("project:atlas", "RIGHT", "right:projectslot") == pytest.approx(1.0)

    # The controller user:atlas signing authorizes the same right transfer.
    _sign(service, cid, "user:atlas")
    service.activate_contract(contract_id=cid, actor_id="user:alice")
    service.settle_contract(contract_id=cid, actor_id="user:alice")
    assert _asset_amount("project:atlas", "RIGHT", "right:projectslot") == pytest.approx(0.0)
    assert _asset_amount("user:alice", "RIGHT", "right:projectslot") == pytest.approx(1.0)
    assert get_contract(cid).status == "SETTLED"


# ---------------------------------------------------------------------------
# 4. Creator / invited / required-unsigned signatures never authorize
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["creator_only", "invited_only", "required_unsigned"])
def test_unsigned_creator_invited_or_required_never_authorizes_debit(env, case):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    any_party = {
        "activate": {"actor_scope": "ANY_PARTY"},
        "settle": {"actor_scope": "ANY_PARTY"},
        "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
    }

    if case == "creator_only":
        # victim created the contract but never signed; mallory (third party)
        # triggers activation.  Creation + any-party trigger is not authority.
        cid = _create(
            service,
            title="creator did not sign",
            terms={"transfers": [_transfer("user:victim", "user:mallory", 100.0)]},
            parties=["user:victim", "user:mallory"],
            required_signers=["user:mallory"],
            creator="user:victim",
            trigger_policy=any_party,
        )
        _sign(service, cid, "user:mallory")
        assert get_contract(cid).status == "SIGNED"
        before = _fingerprint()
        with pytest.raises(ValueError, match="authorization"):
            service.activate_contract(contract_id=cid, actor_id="user:mallory")
        assert _fingerprint() == before
        assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
        assert get_snapshot("user:mallory").cash == pytest.approx(INITIAL)
        return

    if case == "invited_only":
        # victim was invited but never signed; mallory signs and triggers.
        cid = _create(
            service,
            title="invited did not sign",
            terms={"transfers": [_transfer("user:victim", "user:mallory", 100.0)]},
            parties=["user:mallory", "user:alice"],
            required_signers=["user:mallory"],
            invited_parties=["user:victim"],
            creator="user:mallory",
            trigger_policy=any_party,
        )
        _sign(service, cid, "user:mallory")
        assert get_contract(cid).status == "SIGNED"
        assert "user:victim" not in get_contract(cid).signed_parties
        before = _fingerprint()
        with pytest.raises(ValueError, match="authorization"):
            service.activate_contract(contract_id=cid, actor_id="user:mallory")
        assert _fingerprint() == before
        assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
        return

    # Required-but-unsigned payer: the contract cannot even become SIGNED, and
    # triggering it cannot debit the payer.  Once victim actually signs, the
    # same contract becomes valid and pays.
    cid = _create(
        service,
        title="required signer must actually sign",
        terms={"transfers": [_transfer("user:victim", "user:mallory", 100.0)]},
        parties=["user:victim", "user:mallory"],
        required_signers=["user:victim", "user:mallory"],
        creator="user:mallory",
        trigger_policy=any_party,
    )
    _sign(service, cid, "user:mallory")
    assert get_contract(cid).status == "DRAFT"
    before = _fingerprint()
    with pytest.raises(ValueError):
        service.activate_contract(contract_id=cid, actor_id="user:mallory")
    assert _fingerprint() == before
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)

    _sign(service, cid, "user:victim")
    assert get_contract(cid).status == "SIGNED"
    service.activate_contract(contract_id=cid, actor_id="user:mallory")
    service.settle_contract(contract_id=cid, actor_id="user:mallory")
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL - 100.0)
    assert get_snapshot("user:mallory").cash == pytest.approx(INITIAL + 100.0)


# ---------------------------------------------------------------------------
# 5. CASH / EQUITY / RIGHT, top-level settle and rule actions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("asset_type", ["CASH", "EQUITY", "RIGHT"])
@pytest.mark.parametrize("entry", ["settle", "rule"])
def test_each_asset_and_entry_point_requires_signed_payer(env, asset_type, entry):
    room = env.new_room()
    env.set_time(T0)
    service = _service()

    if asset_type == "EQUITY":
        _seed_equity(("user:alice", "user:victim"), "EQUITYX", 5.0)
        good_leg = _transfer("user:alice", "user:bob", 2.0, asset_type="EQUITY", symbol="EQUITYX")
        bad_leg = _transfer("user:victim", "user:bob", 2.0, asset_type="EQUITY", symbol="EQUITYX")
    elif asset_type == "RIGHT":
        _issue_right("user:alice", "right:alice")
        _issue_right("user:victim", "right:victim")
        good_leg = _transfer("user:alice", "user:bob", 1.0, asset_type="RIGHT", symbol="right:alice")
        bad_leg = _transfer("user:victim", "user:bob", 1.0, asset_type="RIGHT", symbol="right:victim")
    else:
        good_leg = _transfer("user:alice", "user:bob", 250.0)
        bad_leg = _transfer("user:victim", "user:bob", 250.0)

    kind = "CUSTOM" if entry == "settle" else "RULES"

    # A) Activation gate: victim is a party but has not signed; alice signed.
    cid_bad = _create(
        service,
        kind=kind,
        title=f"unsigned {asset_type} {entry}",
        terms=_terms_with(bad_leg, entry),
        parties=["user:alice", "user:bob", "user:victim"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, cid_bad, "user:alice")
    assert get_contract(cid_bad).status == "SIGNED"
    victim_before = _asset_amount("user:victim", asset_type, bad_leg["symbol"])
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=cid_bad, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(cid_bad).status == "SIGNED"
    assert _asset_amount("user:victim", asset_type, bad_leg["symbol"]) == pytest.approx(victim_before)

    # B) Authorized contract settles/moves the asset normally.
    cid_good = _create(
        service,
        kind=kind,
        title=f"signed {asset_type} {entry}",
        terms=_terms_with(good_leg, entry),
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, cid_good, "user:alice")
    alice_initial = _asset_amount("user:alice", asset_type, good_leg["symbol"])
    bob_initial = _asset_amount("user:bob", asset_type, good_leg["symbol"])
    service.activate_contract(contract_id=cid_good, actor_id="user:alice")
    if entry == "settle":
        service.settle_contract(contract_id=cid_good, actor_id="user:alice")
    else:
        service.run_rules(contract_id=cid_good, actor_id="user:alice")
    expected_out = 250.0 if asset_type == "CASH" else (2.0 if asset_type == "EQUITY" else 1.0)
    assert _asset_amount("user:bob", asset_type, good_leg["symbol"]) == pytest.approx(
        bob_initial + expected_out
    )
    assert _asset_amount("user:alice", asset_type, good_leg["symbol"]) == pytest.approx(
        alice_initial - expected_out
    )
    assert get_contract(cid_good).status == "SETTLED"

    # C) Legacy/tampered ACTIVE contract: terms changed after signing to an
    # unsigned payer must be rejected at execution with zero side effects and
    # no DEFAULTED status.
    cid_tamper = _create(
        service,
        kind=kind,
        title=f"tampered {asset_type} {entry}",
        terms=_terms_with(good_leg, entry),
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, cid_tamper, "user:alice")
    service.activate_contract(contract_id=cid_tamper, actor_id="user:alice")
    save_contract_terms(cid_tamper, _terms_with(bad_leg, entry), now=datetime.fromisoformat(T0))

    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        if entry == "settle":
            service.settle_contract(contract_id=cid_tamper, actor_id="user:alice")
        else:
            service.run_rules(contract_id=cid_tamper, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(cid_tamper).status == "ACTIVE"
    assert get_contract(cid_tamper).rule_state == {}
    assert _count_events(cid_tamper, "defaulted") == 0
    assert _count_events(cid_tamper, "rule_executed") == 0
    assert _asset_amount("user:victim", asset_type, bad_leg["symbol"]) == pytest.approx(victim_before)


# ---------------------------------------------------------------------------
# 6. Old ACTIVE contracts and post-signature terms changes are re-checked
# ---------------------------------------------------------------------------


def test_preexisting_active_unsigned_contracts_rejected_at_settle_and_run_without_default(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    conn = get_connection()

    # Simulate an old ACTIVE settlement contract whose payer never signed.
    settle_cid = _create(
        service,
        title="legacy active settle",
        terms={"transfers": [_transfer("user:victim", "user:bob", 300.0)]},
        parties=["user:victim", "user:bob", "user:alice"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, settle_cid, "user:alice")
    with conn:
        conn.execute(
            "UPDATE contracts SET status = 'ACTIVE', status_changed_at = ?, activated_at = ? "
            "WHERE contract_id = ?",
            (T0, T0, settle_cid),
        )
    assert get_contract(settle_cid).status == "ACTIVE"
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.settle_contract(contract_id=settle_cid, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(settle_cid).status == "ACTIVE"
    assert _count_events(settle_cid, "defaulted") == 0
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
    assert get_snapshot("user:bob").cash == pytest.approx(INITIAL)

    # Simulate an old ACTIVE rule contract whose rule payer never signed.
    rule_cid = _create(
        service,
        kind="RULES",
        title="legacy active rule",
        terms={"rules": [_rule("r1", [_transfer("user:victim", "user:bob", 300.0)])]},
        parties=["user:victim", "user:bob", "user:alice"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, rule_cid, "user:alice")
    with conn:
        conn.execute(
            "UPDATE contracts SET status = 'ACTIVE', status_changed_at = ?, activated_at = ? "
            "WHERE contract_id = ?",
            (T0, T0, rule_cid),
        )
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.run_rules(contract_id=rule_cid, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(rule_cid).status == "ACTIVE"
    assert get_contract(rule_cid).rule_state == {}
    assert _count_events(rule_cid, "defaulted") == 0
    assert _count_events(rule_cid, "rule_executed") == 0
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
    assert _ledger_rows_for("user:victim") == []


# ---------------------------------------------------------------------------
# 7. Dynamic and zero-valued quantity expressions still require authorization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quantity",
    [
        0.0,
        {"expr": {"op": "sub", "args": [1, 1]}},
        {"expr": {"op": "min", "args": [5.0, {"var": "cash:user:alice"}]}},
        5.0,
    ],
    ids=["literal_zero", "expr_zero", "dynamic_expr", "literal_positive"],
)
@pytest.mark.parametrize("entry", ["settle", "rule"])
def test_dynamic_or_zero_quantity_does_not_bypass_debit_authorization(env, quantity, entry):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    kind = "CUSTOM" if entry == "settle" else "RULES"
    bad_leg = _transfer("user:victim", "user:bob", quantity)
    good_leg = _transfer("user:alice", "user:bob", quantity)

    # Activation gate: an unsigned payer with a zero/dynamic quantity is still
    # rejected because authorization belongs to the leg's payer account.
    cid_bad = _create(
        service,
        kind=kind,
        title="zero expression unsigned payer",
        terms=_terms_with(bad_leg, entry),
        parties=["user:alice", "user:bob", "user:victim"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, cid_bad, "user:alice")
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=cid_bad, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(cid_bad).status == "SIGNED"

    # Execution gate: changing an ACTIVE contract's payer to unsigned victim
    # (even with quantity 0) is rejected before any evaluation/mutation.
    cid_exec = _create(
        service,
        kind=kind,
        title="zero expression tampered payer",
        terms=_terms_with(good_leg, entry),
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    _sign(service, cid_exec, "user:alice")
    service.activate_contract(contract_id=cid_exec, actor_id="user:alice")
    save_contract_terms(cid_exec, _terms_with(bad_leg, entry), now=datetime.fromisoformat(T0))
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        if entry == "settle":
            service.settle_contract(contract_id=cid_exec, actor_id="user:alice")
        else:
            service.run_rules(contract_id=cid_exec, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(cid_exec).status == "ACTIVE"
    assert get_contract(cid_exec).rule_state == {}
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)


# ---------------------------------------------------------------------------
# 8. update_contract_terms / AMEND may store terms but cannot enable activation
# ---------------------------------------------------------------------------


def test_update_and_amend_cannot_smuggle_an_unsigned_payer(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()

    # A) Direct update_contract_terms on a DRAFT contract.
    cid_update = _create(
        service,
        title="draft update terms",
        terms={"clauses": ["v1"]},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
    )
    service.update_contract_terms(
        contract_id=cid_update,
        terms={"transfers": [_transfer("user:victim", "user:alice", 100.0)]},
        actor_id="user:alice",
    )
    assert "user:victim" in get_contract(cid_update).terms_json
    _sign(service, cid_update, "user:alice", "user:bob")
    assert get_contract(cid_update).status == "SIGNED"
    before = _fingerprint()
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=cid_update, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(cid_update).status == "SIGNED"
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)

    # B) AMEND proposal (approved by all parties) adding an unsigned payer.
    cid_amend = _create(
        service,
        title="signed amend terms",
        terms={
            "transfers": [_transfer("user:bob", "user:alice", 100.0)],
            "clauses": ["v1"],
        },
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
    )
    _sign(service, cid_amend, "user:alice", "user:bob")
    proposal = service.create_proposal(
        contract_id=cid_amend,
        proposal_type="AMEND",
        proposer="user:alice",
        details={
            "terms": {
                "transfers": [_transfer("user:victim", "user:alice", 100.0)],
                "clauses": ["v2"],
            }
        },
    )
    assert service.approve_proposal(
        contract_id=cid_amend, proposal_id=proposal, approver="user:alice"
    )["applied"] is False
    assert service.approve_proposal(
        contract_id=cid_amend, proposal_id=proposal, approver="user:bob"
    )["applied"] is True
    # The amended terms are recorded on the SIGNED contract ...
    assert "user:victim" in get_contract(cid_amend).terms_json
    assert get_contract(cid_amend).status == "SIGNED"
    before = _fingerprint()
    # ... but activation is blocked because victim's controller never signed.
    with pytest.raises(ValueError, match="authorization"):
        service.activate_contract(contract_id=cid_amend, actor_id="user:alice")
    assert _fingerprint() == before
    assert get_contract(cid_amend).status == "SIGNED"
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
    assert _count_events(cid_amend, "activated") == 0

    # C) Control: an amendment that keeps a signed payer can still activate
    # and settle normally.
    cid_ok = _create(
        service,
        title="lawful amend",
        terms={"transfers": [_transfer("user:bob", "user:alice", 100.0)], "clauses": ["v1"]},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
    )
    _sign(service, cid_ok, "user:alice", "user:bob")
    ok_proposal = service.create_proposal(
        contract_id=cid_ok,
        proposal_type="AMEND",
        proposer="user:alice",
        details={
            "terms": {"transfers": [_transfer("user:bob", "user:alice", 150.0)], "clauses": ["v2"]}
        },
    )
    service.approve_proposal(contract_id=cid_ok, proposal_id=ok_proposal, approver="user:alice")
    assert service.approve_proposal(
        contract_id=cid_ok, proposal_id=ok_proposal, approver="user:bob"
    )["applied"] is True
    service.activate_contract(contract_id=cid_ok, actor_id="user:alice")
    service.settle_contract(contract_id=cid_ok, actor_id="user:bob")
    assert get_snapshot("user:bob").cash == pytest.approx(INITIAL - 150.0)
    assert get_snapshot("user:alice").cash == pytest.approx(INITIAL + 150.0)


# ---------------------------------------------------------------------------
# 9. system:tick scheduler still enforces authorization, but runs signed contracts
# ---------------------------------------------------------------------------


def test_system_tick_scheduler_enforces_payer_authorization(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    policy = {
        "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"},
    }

    def _make_scheduled(leg: dict, title: str) -> str:
        cid = _create(
            service,
            kind="RULES",
            title=title,
            terms={"rules": [_rule("r1", [leg])]},
            parties=["user:alice", "user:bob"],
            required_signers=["user:alice", "user:bob"],
            creator="user:alice",
            trigger_policy=policy,
        )
        _sign(service, cid, "user:alice", "user:bob")
        service.activate_contract(contract_id=cid, actor_id="user:alice")
        return cid

    good_cid = _make_scheduled(_transfer("user:bob", "user:alice", 100.0), "scheduled signed")
    assert "system:tick" not in get_contract(good_cid).signed_parties

    # A contract that was ACTIVE with a signed payer, then had its terms changed
    # to an unsigned payer (legacy/tampered data) must be rejected by the
    # real scheduler path too.
    bad_cid = _make_scheduled(_transfer("user:bob", "user:alice", 100.0), "scheduled tampered")
    save_contract_terms(
        bad_cid,
        {"rules": [_rule("r1", [_transfer("user:victim", "user:alice", 100.0)])]},
        now=datetime.fromisoformat(T0),
    )

    scheduler = ContractRuleScheduler(
        contract_service=ContractService(SqliteEventStore()),
        batch_size=50,
        max_concurrency=5,
    )
    ids = scheduler._fetch_active_contracts_with_rules(limit=50)
    assert set(ids) == {good_cid, bad_cid}
    stats = asyncio.run(scheduler._run_batch(ids, asyncio.Semaphore(1)))
    assert stats["candidates"] == 2
    assert stats["completed"] == 1
    assert stats["failed"] == 1

    # Signed contract paid once under system:tick.
    assert get_snapshot("user:bob").cash == pytest.approx(INITIAL - 100.0)
    assert get_snapshot("user:alice").cash == pytest.approx(INITIAL + 100.0)
    assert get_contract(good_cid).status == "SETTLED"
    assert get_contract(good_cid).rule_state["r1"]["runs"] == 1

    # Unsigned payer contract was rejected with zero economic side effects and
    # is not marked DEFAULTED.
    assert get_contract(bad_cid).status == "ACTIVE"
    assert get_contract(bad_cid).rule_state == {}
    assert _count_events(bad_cid, "rule_executed") == 0
    assert _count_events(bad_cid, "defaulted") == 0
    assert get_snapshot("user:victim").cash == pytest.approx(INITIAL)
    assert _ledger_rows_for("user:victim") == []
    # Only the signed contract's legs reached the ledger.
    assert sorted(_ledger_rows_for("user:alice")) == [("CASH", 100.0)]
    assert sorted(_ledger_rows_for("user:bob")) == [("CASH", -100.0)]
    # The unauthorized contract's own events/terms/status were not changed by
    # the scheduler attempt (the only permitted write is its scheduler cursor).
    bad_events_before = _count_events(bad_cid)
    # Direct trusted system execution is also rejected with zero side effects.
    before_direct = _fingerprint()
    with trusted_system_execution():
        with pytest.raises(ValueError, match="authorization"):
            service.run_rules(contract_id=bad_cid, actor_id="system:tick")
    assert _fingerprint() == before_direct
    assert _count_events(bad_cid) == bad_events_before
    assert get_contract(bad_cid).status == "ACTIVE"
    assert get_contract(bad_cid).rule_state == {}


# ---------------------------------------------------------------------------
# 10. Normal blue-gold playthrough (entrusted / independent + next_day) still works
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["entrusted", "independent"])
def test_normal_bluegold_playthrough_still_authorized_and_settles(env, mode):
    room = env.new_room(seed_accounts=False)
    env.set_time(D1)
    scenario = BlueGoldScenarioService()
    start = scenario.start(
        now=D1,
        external_outcome="B",
        customer_offer=DEFAULT_CUSTOMER_OFFER,
        financing_mode=mode,
    )
    contracts = ContractService(SqliteEventStore())

    info_id = start["contracts"]["info"]
    contracts.sign_contract(contract_id=info_id, signer="user:bluegold")
    contracts.activate_contract(contract_id=info_id, actor_id="user:bluegold")
    contracts.run_rules(contract_id=info_id, actor_id="user:bluegold")

    env.set_time(D2_12)
    resolved = scenario.resolve_external(now=D2_12)
    env.set_time(D2_15)

    if mode == "independent":
        loan_id = resolved["contracts"]["loan"]
        contracts.sign_contract(contract_id=loan_id, signer="user:bluegold")
        contracts.activate_contract(contract_id=loan_id, actor_id="user:bluegold")
        contracts.run_rules(contract_id=loan_id, actor_id="user:bluegold")
        assert get_contract(loan_id).status == "SETTLED"

    for key in ("repayment", "closing"):
        cid = resolved["contracts"][key]
        contracts.sign_contract(contract_id=cid, signer="user:bluegold")
        contracts.activate_contract(contract_id=cid, actor_id="user:bluegold")
    closing_id = resolved["contracts"]["closing"]
    contracts.run_rules(contract_id=closing_id, actor_id="user:bluegold")
    assert get_contract(closing_id).status == "SETTLED"

    env.set_time(D3_12)
    final = scenario.next_day(now=D3_12)  # includes external next_day_inflow contract
    outcome = final["outcome"]
    assert outcome["project_succeeded"] is True
    assert outcome["next_day_inflow"] == pytest.approx(NEXT_DAY_INFLOW)
    assert outcome["loan_repaid"] == pytest.approx(LOAN_REPAYMENT)
    assert outcome["repayment_contract_status"] == "SETTLED"
    assert outcome["seller_paid"] == pytest.approx(credits(80))

    # External inflow paid from external:repayment only after its own signature;
    # project accounts paid only through their user controllers' signatures.
    assert get_snapshot("external:repayment").cash == pytest.approx(0.0)
    assert get_snapshot(PROJECT_ACCOUNTS["bluegold"]).cash == pytest.approx(credits(68))
    assert get_snapshot(PROJECT_ACCOUNTS["bank"]).cash == pytest.approx(credits(21))
    assert get_snapshot(SELLER_ACCOUNT).cash == pytest.approx(credits(80))
    assert get_snapshot(PROJECT_ACCOUNTS["logistics"]).cash == pytest.approx(credits(2))
