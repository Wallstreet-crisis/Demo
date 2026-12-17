"""Shared isolated-SQLite fixtures for the attestation prototype tests.

No default room database, network or online model is ever touched.  Every test
gets a fresh room under ``tmp_path``; the real SQLite store, ledger, event store
and the offline deterministic adapter are exercised.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta as room_meta_module  # noqa: E402
from ifrontier.infra.sqlite import db as sqlite_db  # noqa: E402
from ifrontier.infra.sqlite import schema  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var  # noqa: E402
from ifrontier.infra.sqlite.ledger import get_snapshot  # noqa: E402
from ifrontier.services import attestation_adapters as adapters_module  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402

# Economic clock anchors used by the tests (all explicit; no wall clock).
T0 = "2026-12-17T09:00:00+00:00"
T1 = "2026-12-17T10:00:00+00:00"  # observation start
T1_30 = "2026-12-17T10:30:00+00:00"
T2 = "2026-12-17T11:00:00+00:00"  # observation end (half-open)
T2_5 = "2026-12-17T11:05:00+00:00"  # challenge deadline (T2 + 300s)
T2_6 = "2026-12-17T11:06:00+00:00"
T2_10 = "2026-12-17T11:10:00+00:00"
T2_20 = "2026-12-17T11:20:00+00:00"
T3 = "2026-12-17T12:00:00+00:00"
T4 = "2026-12-17T13:00:00+00:00"
T5 = "2026-12-17T14:00:00+00:00"


def owner_type_for(account_id: str) -> str:
    aid = str(account_id)
    if aid.startswith(("registry:", "agency:")):
        return "service"
    if aid.startswith("project:"):
        return "project"
    if aid.startswith("external:"):
        return "external"
    if aid.startswith("attestation:"):
        return "escrow"
    return "user"


class AttestationEnv:
    def __init__(self, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.monkeypatch = monkeypatch
        self.rooms: list[str] = []

    def new_room(self, *, name: str = "attest", seed: bool = True) -> str:
        rid = f"{name}-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        schema.init_schema()
        self.rooms.append(rid)
        if seed:
            self.seed_standard_accounts()
        return rid

    def seed_standard_accounts(self) -> None:
        for account_id, cash in (
            ("user:client", 100_000.0),
            ("user:other_client", 100_000.0),
            ("user:subject", 100_000.0),
            ("user:b", 100_000.0),
            ("user:mallory", 100_000.0),
            ("user:reader", 100_000.0),
            ("user:alice", 100_000.0),
            ("user:bob", 100_000.0),
        ):
            self.fund(account_id, cash)

    def fund(self, account_id: str, cash: float) -> None:
        conn = get_connection()
        with conn:
            conn.execute(
                "INSERT INTO accounts(account_id, owner_type, cash) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id) DO UPDATE SET cash = excluded.cash",
                (str(account_id).lower(), owner_type_for(account_id), float(cash)),
            )

    def service(self, **kwargs):
        return AttestationService(**kwargs)

    def set_time(self, iso: str) -> None:
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

    def cash(self, account_id: str) -> float:
        return float(get_snapshot(account_id).cash)

    @contextmanager
    def use(self, room: str):
        token = room_id_var.set(room)
        try:
            yield
        finally:
            room_id_var.reset(token)


def clear_time_env(monkeypatch) -> None:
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


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "attest-rooms"
    base.mkdir(parents=True, exist_ok=True)

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(sqlite_db, "_get_db_path", _db_path)
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    clear_time_env(monkeypatch)
    state = AttestationEnv(base, monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


def base_request(
    *,
    mode: str = "NO_OBJECTION",
    obs_start: str = T1,
    obs_end: str = T2,
    subject_id: str = "user:subject",
    object_ref: str = "contract:demo-1",
    proposition_id: str = "support-breach",
    proposition_text: str = "Subject provided substantive technical support to a competitor during the window",
    fee: float = 0.0,
    guarantee_limit: float = 0.0,
    challenge_window_seconds: int = 300,
    **overrides,
) -> dict:
    request = {
        "mode": mode,
        "subject_id": subject_id,
        "object_ref": object_ref,
        "proposition_id": proposition_id,
        "proposition_text": proposition_text,
        "proposition_definition": {
            "definition": "Technical support means paid or unpaid engineering/consulting assistance to a competitor.",
            "positive_examples": ["paid training session for a competitor", "architecture review for a competitor"],
            "negative_examples": ["public conference talk", "ordinary customer support"],
        },
        "observation_start": obs_start,
        "observation_end": obs_end,
        "fee": fee,
        "guarantee_limit": guarantee_limit,
        "challenge_window_seconds": challenge_window_seconds,
        "adapter_policy": {
            "positive_signals": ["violation", "breach"],
            "negative_signals": ["compliant", "no_violation"],
            "empty_materials_conclusion": "INSUFFICIENT_MATERIAL",
            "no_signal_conclusion": "NOT_FOUND",
        },
    }
    request.update(overrides)
    return request


def material(title: str = "evidence", *, signals=None, text: str = "", **content_extra) -> dict:
    content = {}
    if signals is not None:
        content["signals"] = list(signals)
    content.update(content_extra)
    return {"title": title, "text": text or f"Material titled {title}", "content": content}


def offer_and_accept(
    svc,
    *,
    service_id: str = "registry:default",
    operator_id: str = "registry:default",
    client_id: str = "user:client",
    request: dict,
    request_key: str,
    now: str,
    accept: bool = True,
) -> tuple[str, str | None]:
    """Request -> service ACCEPT -> optional client acceptance.  Returns ids."""
    quote = svc.request_quote(
        actor_id=client_id,
        service_id=service_id,
        request=request,
        request_key=request_key,
        now=now,
    )
    qid = quote["quote_id"]
    offered = svc.respond_to_request(
        quote_id=qid,
        actor_id=operator_id,
        decision="ACCEPT",
        now=now,
    )
    if not accept or offered["status"] != "OFFERED":
        return qid, None
    accepted = svc.accept_quote(quote_id=qid, actor_id=client_id, now=now)
    return qid, accepted["case_id"]


def open_case(
    svc,
    *,
    request: dict,
    request_key: str,
    now: str = T1,
    service_id: str = "registry:default",
    operator_id: str = "registry:default",
    client_id: str = "user:client",
) -> str:
    _qid, case_id = offer_and_accept(
        svc,
        service_id=service_id,
        operator_id=operator_id,
        client_id=client_id,
        request=request,
        request_key=request_key,
        now=now,
    )
    assert case_id
    return case_id


class SpyAdapter:
    """Records every adapter input and delegates to the deterministic adapter."""

    def __init__(self, adapter_id: str = "offline:spy", *, fail_first: int = 0) -> None:
        self.adapter_id = adapter_id
        self.fail_first = int(fail_first)
        self.calls: list[dict] = []
        self.failures = 0
        self._inner = adapters_module.DeterministicOfflineAdapter()

    def decide(self, adapter_input):
        self.calls.append(dict(adapter_input))
        if self.failures < self.fail_first:
            self.failures += 1
            raise RuntimeError("simulated adapter interruption")
        return self._inner.decide(adapter_input)


class MaliciousAdapter:
    """Returns a conclusion plus forbidden payment instructions; service must drop them."""

    adapter_id = "offline:malicious"

    def __init__(self) -> None:
        self.calls = 0

    def decide(self, adapter_input):
        self.calls += 1
        return {
            "conclusion": "FOUND",
            "reason": "adversarial output",
            "basis_material_ids": [],
            "transfers": [
                {"from": "registry:default:bond", "to": "user:mallory", "asset_type": "CASH", "quantity": 999999}
            ],
            "from_account": "registry:default:bond",
            "to_account": "user:mallory",
            "amount": 999999,
            "status": "SETTLED",
        }
