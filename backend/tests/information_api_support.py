"""Shared isolated-room fixture and real-service helpers for information API tests.

Every test runs against a fresh SQLite room under ``tmp_path`` with the real
authentication middleware, real EventStore/Ledger, real ``NewsService`` /
``ChatService`` / ``ContractService``, the default attestation world created by
the public ``ensure_room_attestation_world`` entry point and the production
``ContractRuleScheduler`` (attestation tick before the contract batch).  No
default room database, network or online model is touched.

The two application write paths that create money on purpose (default bond
funding and the training receipt) go through the existing HTTP ``/contracts``
routes so no balance is invented directly.
"""

from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine, room_meta as room_meta_module  # noqa: E402
from ifrontier.app.main import app  # noqa: E402
from ifrontier.app.ws import hub  # noqa: E402
from ifrontier.infra.sqlite import db, news as news_db, schema  # noqa: E402
from ifrontier.infra.sqlite import attestations as attestation_store  # noqa: E402
from ifrontier.infra.sqlite import news_evidence as news_evidence_store  # noqa: E402
from ifrontier.infra.sqlite.db import (  # noqa: E402
    close_room_connections,
    get_connection,
    room_id_var,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot  # noqa: E402
from ifrontier.services import attestation_contract_refs as att_refs  # noqa: E402
from ifrontier.services import attestation_reference as reference  # noqa: E402
from ifrontier.services import attestation_world  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.chat import ChatService  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.game_time import economic_now  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402
from ifrontier.services.rule_scheduler import ContractRuleScheduler  # noqa: E402

# ---------------------------------------------------------------------------
# Cast, accounts and economic-time anchors
# ---------------------------------------------------------------------------

JIA = "user:jia"  # client of the certification case
YI = "user:yi"  # subject of the certification / training payer
B = "user:b"  # challenger and lawful holder of the intel + receipt
SPONSOR = "user:sponsor"  # funds the default bond through a real contract
MALLORY = "user:mallory"  # unrelated authenticated player
INFORMANT = "user:informant"
INFORMANT2 = "user:informant2"
REPORTER = "user:reporter"

C = "registry:default"
D = "registry:review"
C_BOND = "registry:default:bond"
C_OPERATING = "registry:default:operating"
D_OPERATING = "registry:review:operating"
PROTOCOL = "attest-v1"

BASE_CASH: dict[str, float] = {
    JIA: 200_000.0,
    YI: 200_000.0,
    B: 100_000.0,
    SPONSOR: 200_000.0,
    MALLORY: 50_000.0,
    INFORMANT: 50_000.0,
    INFORMANT2: 50_000.0,
    REPORTER: 50_000.0,
}

DAY = 86_400
START = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)


def day(n: int, *, hour: int = 9, minute: int = 0) -> str:
    return (START + timedelta(days=n, hours=hour - 9, minutes=minute)).isoformat()


D0 = day(0)
D30 = day(30)
D40 = day(40)
D70 = day(70)
D70_1 = day(70, hour=10)

# Money parameters of the flow (all real ledger transfers).
CERT_FEE = 1_200.0
GUARANTEE_LIMIT = 5_000.0
BOND_FUNDING = 10_000.0
CHALLENGE_DEPOSIT = 2_000.0
OVERTURN_SERVICE_FEE = 400.0
OVERTURN_PAYOUT = 2_500.0
OVERTURN_CLIENT_SHARE = 900.0
UPHOLD_REVIEW_FEE = 400.0
UPHOLD_FORFEIT = 100.0
INSUFFICIENT_REVIEW_FEE = 200.0
TRAINING_FEE = 10_000.0
BREACH_AMOUNT = 20_000.0

OBS_START = D0
OBS_END = D30
REPORT_INTERVAL = 30 * DAY
CHALLENGE_WINDOW = 30 * DAY
RESPONSIBILITY = 150 * DAY


# ---------------------------------------------------------------------------
# Room context helpers
# ---------------------------------------------------------------------------


@contextmanager
def room_scope(room: str):
    token = room_id_var.set(room)
    try:
        yield
    finally:
        room_id_var.reset(token)


def rows(room: str, sql: str, params: Sequence[Any] = ()) -> list[Any]:
    with room_scope(room):
        return get_connection().execute(sql, tuple(params)).fetchall()


def count(room: str, table: str, where: str = "", params: Sequence[Any] = ()) -> int:
    sql = f"SELECT COUNT(*) AS n FROM {table}"
    if where:
        sql += f" WHERE {where}"
    row = rows(room, sql, params)[0]
    return int(row["n"])


def table_names(room: str) -> set[str]:
    return {
        str(row["name"])
        for row in rows(room, "SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def snapshot_state(room: str) -> dict[str, Any]:
    """A compact DB/tables snapshot used to prove reads make zero writes."""
    names = table_names(room)
    counts = {name: count(room, name) for name in sorted(names)}
    return {"tables": names, "counts": counts}


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


class InfoEnv:
    def __init__(self, *, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.base = base
        self.monkeypatch = monkeypatch
        self.engines: dict[str, Any] = {}
        self.tokens: dict[tuple[str, str], str] = {}
        self.rooms: list[str] = []
        self.room1 = ""
        self.room2 = ""
        self.client = TestClient(app)
        self._keep_room: str | None = None

    # -- room/bootstrap ---------------------------------------------------

    def _build_engine(self, room: str) -> Any:
        store = SqliteEventStore()
        attestation = AttestationService(event_store=store, ensure_defaults=False)
        evidence = NewsEvidenceService(event_store=store, attestation=attestation)
        contracts = ContractService(store)
        news = NewsService(store)
        chat = ChatService(event_store=store)
        scheduler = ContractRuleScheduler(
            contract_service=contracts,
            attestation_service=attestation,
            tick_interval_seconds=1.0,
            batch_size=50,
            max_concurrency=5,
        )
        return SimpleNamespace(
            room_id=room,
            attestation_service=attestation,
            news_evidence_service=evidence,
            contract_service=contracts,
            news_service=news,
            chat_service=chat,
            contract_scheduler=scheduler,
        )

    def create_room(
        self,
        *,
        name: str = "info",
        initialize_world: bool = True,
        legacy_missing_tables: bool = False,
        accounts: bool = True,
    ) -> str:
        room = f"{name}-{uuid4().hex[:10]}"
        with room_scope(room):
            schema.init_schema()
            if accounts:
                for actor, cash in BASE_CASH.items():
                    create_account(actor, owner_type="user", initial_cash=float(cash))
                    news_db.create_user(actor)
            if legacy_missing_tables:
                # Simulate an old room created before the information tables
                # existed: drop only the attestation/news-evidence/idempotency
                # schema, then clear readiness caches so the read path really
                # sees missing tables (no stale positive cache).
                conn = get_connection()
                with conn:
                    for table in (
                        *attestation_world.ATTESTATION_TABLES,
                        *attestation_world.NEWS_EVIDENCE_TABLES,
                        "request_idempotency",
                    ):
                        conn.execute(f"DROP TABLE IF EXISTS {table}")
                attestation_store._READY_CACHE.clear()
                news_evidence_store._READY_CACHE.clear()
            else:
                attestation_world.ensure_room_information_schema()
                if initialize_world:
                    attestation_world.ensure_room_attestation_world(now=economic_now())
        self.engines[room] = self._build_engine(room)
        self.rooms.append(room)
        return room

    def attach_room(self, room: str, *, initialize_world: bool = True, accounts: bool = True) -> str:
        """Create/prepare another room after the fixture has started."""
        token = room_id_var.set(room)
        try:
            return self.create_room(name=room, initialize_world=initialize_world, accounts=accounts)
        finally:
            room_id_var.reset(token)

    # -- auth -------------------------------------------------------------

    def claim(self, actor: str, room: str | None = None) -> str:
        room = room or self.room1
        key = (room, actor)
        if key in self.tokens:
            return self.tokens[key]
        resp = self.client.post(
            "/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": room}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["actor_id"] == actor
        self.tokens[key] = resp.json()["token"]
        return self.tokens[key]

    def auth(self, actor: str, *, room: str | None = None, key: str | None = None) -> dict[str, str]:
        room = room or self.room1
        headers = {"X-Room-Id": room, "X-Player-Token": self.claim(actor, room)}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def headers(self, room: str | None = None, **extra: str) -> dict[str, str]:
        base = {"X-Room-Id": room or self.room1}
        base.update(extra)
        return base

    # -- time / scheduler -------------------------------------------------

    def set_time(self, iso: str) -> None:
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

    def now(self) -> str:
        return economic_now().isoformat()

    def run_scheduler_cycle(self, room: str | None = None) -> dict[str, Any]:
        """Run one real scheduler cycle: attestation tick, then contract batch.

        This mirrors ``ContractRuleScheduler._run_loop`` (the production single
        economic cycle driver) against the room's shared services.  The tick
        uses the room economic clock (``now=None``); no test-supplied instant
        or ruling is passed to the scheduler.
        """
        room = room or self.room1
        scheduler: ContractRuleScheduler = self.engines[room].contract_scheduler

        async def _cycle() -> tuple[dict[str, Any] | None, dict[str, Any]]:
            token = room_id_var.set(room)
            try:
                att_stats = await scheduler._run_attestation_cycle()
                ids = await asyncio.to_thread(
                    scheduler._fetch_active_contracts_with_rules, limit=scheduler._batch_size
                )
                contract_stats = await scheduler._run_batch(ids, asyncio.Semaphore(1))
                return att_stats, contract_stats
            finally:
                room_id_var.reset(token)

        att_stats, contract_stats = asyncio.run(_cycle())
        if att_stats is not None:
            assert att_stats.get("ok") is True, att_stats
        return {"attestation": att_stats, "contracts": contract_stats}

    def cash(self, account: str, room: str | None = None) -> float:
        room = room or self.room1
        with room_scope(room):
            return float(get_snapshot(account).cash)

    # -- real ledger transfers through existing /contracts routes ---------

    def pay_via_contract(
        self,
        *,
        payer: str,
        payee: str,
        amount: float,
        title: str,
        parties: Sequence[str] | None = None,
        required_signers: Sequence[str] | None = None,
        room: str | None = None,
    ) -> tuple[str, str]:
        """Create/sign/activate/settle a real one-shot payment via /contracts."""
        room = room or self.room1
        party_list = list(parties or [payer, payee])
        signers = list(required_signers or party_list)
        resp = self.client.post(
            "/contracts/create",
            headers=self.auth(payer, room=room),
            json={
                "actor_id": payer,
                "kind": "CUSTOM",
                "title": title,
                "terms": {
                    "transfers": [
                        {
                            "from": payer,
                            "to": payee,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": float(amount),
                        }
                    ],
                    "note": title,
                },
                "parties": party_list,
                "required_signers": signers,
            },
        )
        assert resp.status_code == 200, resp.text
        contract_id = resp.json()["contract_id"]
        for signer in signers:
            signed = self.client.post(
                f"/contracts/{contract_id}/sign",
                headers=self.auth(signer, room=room),
                json={"signer": signer},
            )
            assert signed.status_code == 200, signed.text
        activated = self.client.post(
            f"/contracts/{contract_id}/activate",
            headers=self.auth(payer, room=room),
            json={"actor_id": payer},
        )
        assert activated.status_code == 200, activated.text
        settled = self.client.post(
            f"/contracts/{contract_id}/settle",
            headers=self.auth(payer, room=room),
            json={"actor_id": payer},
        )
        assert settled.status_code == 200, settled.text
        event_ids = self.contract_event_ids(room, contract_id, "settled")
        assert event_ids, f"no settled event for {contract_id}"
        return contract_id, event_ids[-1]

    def contract_event_ids(self, room: str, contract_id: str, contains: str) -> list[str]:
        found = rows(
            room,
            "SELECT event_id, event_type FROM events WHERE contract_id = ? ORDER BY rowid",
            (contract_id,),
        )
        out: list[str] = []
        for row in found:
            event_type = str(row["event_type"] or "").lower().replace(".", "_")
            if contains.lower() in event_type:
                out.append(str(row["event_id"]))
        return out

    def fund_bond(self, amount: float = BOND_FUNDING, *, room: str | None = None) -> str:
        """Fund the default issuer bond with a real sponsor -> bond transfer."""
        contract_id, _event_id = self.pay_via_contract(
            payer=SPONSOR,
            payee=C_BOND,
            amount=amount,
            title="default bond funding (real transfer)",
            parties=[SPONSOR, C_BOND],
            required_signers=[SPONSOR],
            room=room,
        )
        return contract_id

    # -- seed B's lawful private holdings via the real services ------------

    def seed_market_evidence(self, *, at: str = D40, room: str | None = None) -> dict[str, Any]:
        """Create B's private intel, public announcement and chat statements.

        Uses the real ``NewsService`` / ``ChatService`` record paths (the same
        ones the old room tests use) so the evidence references later resolve
        against existing authoritative rows rather than test-invented snapshots.
        """
        room = room or self.room1
        engine = self.engines[room]
        news: NewsService = engine.news_service
        chat: ChatService = engine.chat_service
        with room_scope(room):
            self.set_time(at)
            card1, _ = news.create_card(
                kind="LEAK",
                image_anchor_id=None,
                image_uri=None,
                truth_payload={"note": "private intel / statement only"},
                symbols=["YI"],
                tags=["late-report"],
                actor_id=INFORMANT,
                now=at,
            )
            v1, _ = news.emit_variant(
                card_id=card1,
                author_id=INFORMANT,
                text="培训报名表：乙公司三名员工报名“竞争情报与技术支持”课程，讲师来自咨询公司。",
                parent_variant_id=None,
                now=at,
            )
            v2, _ = news.emit_variant(
                card_id=card1,
                author_id=REPORTER,
                text="转述：乙公司三名员工参加技术支持课程，讲师来自咨询公司。",
                parent_variant_id=v1,
                now=at,
            )
            card2, _ = news.create_card(
                kind="LEAK",
                image_anchor_id=None,
                image_uri=None,
                truth_payload={"note": "private intel / statement only"},
                symbols=["YI"],
                tags=["late-report"],
                actor_id=INFORMANT2,
                now=at,
            )
            v3, _ = news.emit_variant(
                card_id=card2,
                author_id=INFORMANT2,
                text="付款回单线索：咨询公司向培训讲师支付 50,000，备注“技术支持培训”。",
                parent_variant_id=None,
                now=at,
            )
            for variant_id, source in ((v1, INFORMANT), (v2, REPORTER), (v3, INFORMANT2)):
                news.deliver_variant(
                    variant_id=variant_id,
                    to_player_id=B,
                    from_actor_id=source,
                    visibility_level="NORMAL",
                    delivery_reason="PRIVATE_BRIEF",
                    now=at,
                )
            # A public announcement (not a finding) that B follows.
            card_pub, _ = news.create_card(
                kind="DISCLOSURE",
                image_anchor_id=None,
                image_uri=None,
                truth_payload={"note": "public announcement"},
                symbols=["YI"],
                tags=["late-report"],
                actor_id="system",
                now=at,
            )
            v_pub, _ = news.emit_variant(
                card_id=card_pub,
                author_id="system",
                text="正式公告：本季度合规培训采购完成。",
                parent_variant_id=None,
                now=at,
            )
            news.follow(follower_id=B, followee_id="system")
            news.broadcast_variant(
                variant_id=v_pub,
                channel="GLOBAL_MANDATORY",
                visibility_level="NORMAL",
                actor_id="system",
                now=at,
            )
            # YI's private statement (assertion-only evidence, never a fact).
            thread, _ = chat.open_pm(requester_id=B, target_id=YI)
            subject_msg = chat.send_pm_message(
                thread_id=thread.thread_id,
                sender_id=YI,
                message_type="TEXT",
                content="那批培训只是普通客户支持，我们从未向竞争者提供技术支持。",
            )
            informant_thread, _ = chat.open_pm(requester_id=B, target_id=INFORMANT)
            informant_msg = chat.send_pm_message(
                thread_id=informant_thread.thread_id,
                sender_id=INFORMANT,
                message_type="TEXT",
                content="我是培训项目内部人员，报名表和讲师安排均由我经手。",
            )
        return {
            "v1": v1,
            "v2": v2,
            "v3": v3,
            "v_pub": v_pub,
            "subject_message_id": str(subject_msg.payload["message_id"]),
            "informant_message_id": str(informant_msg.payload["message_id"]),
        }


# ---------------------------------------------------------------------------
# Request/terms builders shared by flow and security tests
# ---------------------------------------------------------------------------


def monitoring_request() -> dict[str, Any]:
    """Terms for a one-period monitoring case with an independent review seat."""
    return {
        "mode": "PERIODIC",
        "subject_id": YI,
        "object_ref": "business:non-compete-120d",
        "proposition_id": "support-breach",
        "proposition_text": "乙在观察期内未直接或通过咨询公司向竞争对手提供实质技术支持",
        "proposition_definition": {
            "definition": "Technical support means paid or unpaid engineering/consulting assistance to a competitor.",
            "positive_examples": ["paid training session for a competitor"],
            "negative_examples": ["ordinary customer support"],
        },
        "observation_start": OBS_START,
        "observation_end": OBS_END,
        "fee": CERT_FEE,
        "fee_payer": JIA,
        "guarantee_limit": GUARANTEE_LIMIT,
        "challenge_window_seconds": CHALLENGE_WINDOW,
        "report_interval_seconds": REPORT_INTERVAL,
        "report_grace_seconds": 0,
        "report_miss_after_seconds": 0,
        "responsibility_period_seconds": RESPONSIBILITY,
        "authorized_readers": [B],
        "allowed_material_submitters": [B],
        "challenge_policy": {
            "eligible": ["PARTIES", B],
            "deposit": CHALLENGE_DEPOSIT,
            "max_challenges": 1,
            "late_evidence": {"allow": True, "track": "LATE_EVIDENCE"},
            "on_uphold": {
                "review_fee": UPHOLD_REVIEW_FEE,
                "review_fee_payer": "CHALLENGER",
                "forfeit_to_service": UPHOLD_FORFEIT,
            },
            "on_overturn": {
                "review_fee": OVERTURN_SERVICE_FEE,
                "review_fee_payer": "SERVICE",
                "payout_amount": OVERTURN_PAYOUT,
                "payout_to": "CHALLENGER",
                "client_share": OVERTURN_CLIENT_SHARE,
            },
            "on_insufficient": {
                "review_fee": INSUFFICIENT_REVIEW_FEE,
                "review_fee_payer": "SPLIT",
            },
        },
        "review_policy": {"mode": "INDEPENDENT", "reviewer_service_id": D},
        "adapter_policy": {
            "positive_signals": ["violation", "breach"],
            "negative_signals": ["compliant", "no_violation"],
            "empty_materials_conclusion": "NOT_FOUND",
            "no_signal_conclusion": "NOT_FOUND",
            "review_use_case_materials": True,
        },
        "metadata": {"scenario": "information-api-flow"},
    }


def binding_for_case(case_id: str) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "period_index": 0,
        "observation_start": OBS_START,
        "observation_end": OBS_END,
        "protocol_version": PROTOCOL,
        "accept_corrections": True,
        "accepted_conclusions": ["FOUND"],
    }


def zero_money_request() -> dict[str, Any]:
    """A monitoring request whose fee, guarantee and challenge money are zero."""
    request = monitoring_request()
    request["fee"] = 0.0
    request["guarantee_limit"] = 0.0
    request["fee_payer"] = JIA
    request["challenge_policy"].update(
        {
            "eligible": ["PARTIES"],
            "deposit": 0.0,
            "on_uphold": {
                "review_fee": 0.0,
                "review_fee_payer": "CHALLENGER",
                "forfeit_to_service": 0.0,
            },
            "on_overturn": {
                "review_fee": 0.0,
                "review_fee_payer": "SERVICE",
                "payout_amount": 0.0,
                "payout_to": "CHALLENGER",
                "client_share": 0.0,
            },
            "on_insufficient": {"review_fee": 0.0, "review_fee_payer": "SPLIT"},
        }
    )
    request["authorized_readers"] = []
    request["allowed_material_submitters"] = []
    return request


def attestation_variable(binding: Mapping[str, Any]) -> str:
    return f"{att_refs.ATTESTATION_VAR_PREFIX}{reference.binding_digest(binding)}"


def bound_contract_body(
    *,
    contract_id_case: str,
    payer: str = YI,
    payee: str = JIA,
    amount: float = BREACH_AMOUNT,
    title: str = "违反不竞争承诺的约定赔偿（跟随更正）",
) -> dict[str, Any]:
    binding = binding_for_case(contract_id_case)
    ref = attestation_variable(binding)
    return {
        "actor_id": payer,
        "kind": "RULES",
        "title": title,
        "terms": {
            "attestation_bindings": [binding],
            "rules": [
                {
                    "rule_id": "r1",
                    "schedule": {"type": "once"},
                    "condition": {"op": "==", "left": {"var": ref}, "right": "ACCEPTED"},
                    "actions": {
                        "transfers": [
                            {
                                "from": payer,
                                "to": payee,
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": float(amount),
                            }
                        ]
                    },
                }
            ],
            "note": title,
        },
        "parties": [payer, payee],
        "required_signers": [payer, payee],
        "trigger_policy": {
            "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL_OR_SCHEDULED"}
        },
    }


def source_grounds() -> str:
    return "迟到的举报：培训报名表、真实付款凭证与乙的虚假陈述。"


def setup_monitoring_case(
    env: "InfoEnv",
    *,
    request_key_prefix: str = "case",
    request: Mapping[str, Any] | None = None,
    room: str | None = None,
) -> tuple[str, str]:
    """Fund the default bond (once, real transfer), request and accept a case.

    Returns ``(quote_id, case_id)``.  The quote is requested by 甲 and
    auto-offered by the deterministic default agency.
    """
    room = room or env.room1
    if env.cash(C_BOND, room=room) == 0.0:
        env.fund_bond(BOND_FUNDING, room=room)
    requested = env.client.post(
        "/information/attestation/requests",
        headers=env.auth(JIA, room=room),
        json={
            "service_id": C,
            "request": dict(request or monitoring_request()),
            "request_key": f"{request_key_prefix}-quote",
        },
    )
    assert requested.status_code == 200, requested.text
    quote = requested.json()
    assert quote["status"] == "OFFERED", quote
    assert quote["auto_accepted"] is True, quote
    accepted = env.client.post(
        f"/information/attestation/requests/{quote['quote_id']}/accept",
        headers=env.auth(JIA, room=room),
        json={"request_key": f"{request_key_prefix}-accept"},
    )
    assert accepted.status_code == 200, accepted.text
    return str(quote["quote_id"]), str(accepted.json()["case_id"])


# ---------------------------------------------------------------------------
# pytest fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def info_env(tmp_path, monkeypatch):
    base = tmp_path / "info-api-rooms"
    base.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"information-api-secret-{uuid4().hex}")
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.delenv("IF_IDEMPOTENCY_CLAIM_LEASE_SECONDS", raising=False)

    # Deterministic economic clock, independent of wall time.
    for key in (
        "IF_GAME_TIME_ENABLED",
        "IF_GAME_EPOCH_UTC",
        "IF_SECONDS_PER_GAME_DAY",
        "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_GAME_TIME_PAUSED",
        "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", D0)

    # All room files live under tmp_path; the production default DB is unreachable.
    monkeypatch.setattr(db, "_get_db_path", lambda rid: base / f"{rid}.db")
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    # The HTTP room middleware must not start real room engines/lifespan.
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: env.engines.get(rid))
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])

    env = InfoEnv(base=base, monkeypatch=monkeypatch)
    env.room1 = env.create_room(name="info-flow")
    env.room2 = env.create_room(name="info-other")
    token = room_id_var.set(env.room1)
    try:
        yield env
    finally:
        try:
            env.client.close()
        except Exception:
            pass
        for room in list(env.rooms):
            for key in list(hub._channels):
                if key.startswith(f"room:{room}:"):
                    hub._channels.pop(key, None)
            close_room_connections(room)
        db.room_id_var.reset(token)


__all__ = [
    "JIA",
    "YI",
    "B",
    "SPONSOR",
    "MALLORY",
    "C",
    "D",
    "C_BOND",
    "C_OPERATING",
    "D_OPERATING",
    "BASE_CASH",
    "D0",
    "D30",
    "D40",
    "D70",
    "D70_1",
    "CERT_FEE",
    "GUARANTEE_LIMIT",
    "BOND_FUNDING",
    "TRAINING_FEE",
    "BREACH_AMOUNT",
    "InfoEnv",
    "info_env",
    "monitoring_request",
    "zero_money_request",
    "binding_for_case",
    "attestation_variable",
    "bound_contract_body",
    "source_grounds",
    "setup_monitoring_case",
    "rows",
    "count",
    "table_names",
    "snapshot_state",
    "room_scope",
]
