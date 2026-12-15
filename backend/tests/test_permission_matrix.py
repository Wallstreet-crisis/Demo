"""C3 / D1 信息边界与出局权限矩阵（设计/08 D1，设计/09 可见性）。

角色矩阵：A 玩家、B 对手、托管秘书（HostingAgent + UserCapabilityFacade）、NPC/bot、
旁观者、另一房间同名 A。每行尽量同时覆盖 HTTP、WS、缓存/服务实例、模型输入、
日志摘要与重连/重新读取。

说明：
- 所有数据库都在 tmp_path 下的独立房间文件中创建；不接触真实玩家库。
- 无外部模型调用：托管代理的 LlmClient 用进程内替身捕获输入快照。
- 已知 api.py 缺口用 xfail(strict=True) 记录；修复后这些用例会变成 XPASS 提示更新。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api
from ifrontier.app import room_engine
from ifrontier.app.main import app
from ifrontier.app.ws import hub
from ifrontier.infra.sqlite import contracts as contracts_db
from ifrontier.infra.sqlite import db, news as news_db, schema
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.hosting import upsert_hosting_state
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.chat import ChatService
from ifrontier.services.contract_agent import ContractAgent
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.hosting_scheduler import HostingScheduler
from ifrontier.services.news import NewsService
from ifrontier.services.user_capabilities import UserCapabilityFacade

ALICE = "user:alice"
BOB = "user:bob"
CAROL = "user:carol"
OBSERVER = "user:observer"
BOT = "bot:inst:1"
MALLORY = "user:mallory"


def _marker(tag: str) -> str:
    return f"SECRET-{tag}-{uuid.uuid4().hex}"


@contextmanager
def _use_room(room_id: str):
    token = db.room_id_var.set(room_id)
    try:
        yield
    finally:
        db.room_id_var.reset(token)


def _init_room(room_id: str) -> None:
    with _use_room(room_id):
        schema.init_schema()
        for account_id, cash in (
            (ALICE, 10_000.0),
            (BOB, 10_000.0),
            (CAROL, 10_000.0),
            (OBSERVER, 10_000.0),
            (MALLORY, 10_000.0),
            (BOT, 500.0),
        ):
            create_account(account_id, owner_type="user", initial_cash=cash)
        for uid in (ALICE, BOB, CAROL, OBSERVER, MALLORY, BOT):
            news_db.create_user(uid)


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "permission-rooms"
    base.mkdir(parents=True, exist_ok=True)
    room1 = f"perm1-{uuid.uuid4().hex[:10]}"
    room2 = f"perm2-{uuid.uuid4().hex[:10]}"

    monkeypatch.setattr(db, "_get_db_path", lambda rid: base / f"{rid}.db")
    # HTTP middleware checks room activity; keep it from starting real room engines.
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    # Never let a broadcast trigger a real bot/LLM reaction in tests.
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])

    token = db.room_id_var.set(room1)
    schema.init_schema()
    for account_id, cash in (
        (ALICE, 10_000.0),
        (BOB, 10_000.0),
        (CAROL, 10_000.0),
        (OBSERVER, 10_000.0),
        (MALLORY, 10_000.0),
        (BOT, 500.0),
    ):
        create_account(account_id, owner_type="user", initial_cash=cash)
    for uid in (ALICE, BOB, CAROL, OBSERVER, MALLORY, BOT):
        news_db.create_user(uid)

    client = TestClient(app)
    try:
        yield SimpleNamespace(
            room1=room1,
            room2=room2,
            base=base,
            client=client,
            headers={"X-Room-Id": room1},
        )
    finally:
        for key in list(hub._channels):
            if key.startswith(f"room:{room1}:") or key.startswith(f"room:{room2}:"):
                hub._channels.pop(key, None)
        for rid in (room1, room2):
            db.close_connection(rid)
        db.room_id_var.reset(token)


def _news_service() -> NewsService:
    return NewsService(SqliteEventStore())


def _contract_service() -> ContractService:
    return ContractService(SqliteEventStore())


def _chat_service() -> ChatService:
    return ChatService(event_store=SqliteEventStore())


def _room_event_socket(room_id: str) -> set:
    sock = AsyncMock()
    hub._channels[f"room:{room_id}:events"] = {sock}
    return {sock}


def _sent_text(sock) -> str:
    return "".join(str(call.args[0]) for call in sock.send_text.await_args_list)


def _make_private_and_public_news(env, *, with_truth: str = "TRUTH") -> dict:
    """A 拥有带内部真相的卡：私有原件投给 A，公开删节版广播给全房间。"""
    ns = _news_service()
    secret_orig = _marker("ORIGINAL")
    secret_truth = _marker(with_truth)
    abridged = f"PUBLIC-ABRIDGED-{uuid.uuid4().hex[:8]}"
    card_id, _ = ns.create_card(
        kind="EARNINGS",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"secret": secret_truth, "impact": 0.5},
        symbols=["BLUEGOLD"],
        tags=[],
        actor_id=ALICE,
    )
    private_variant, _ = ns.emit_variant(card_id=card_id, author_id=ALICE, text=secret_orig)
    public_variant, _ = ns.emit_variant(card_id=card_id, author_id=ALICE, text=abridged)
    ns.deliver_variant(
        variant_id=private_variant,
        to_player_id=ALICE,
        from_actor_id=ALICE,
        visibility_level="PRIVATE",
        delivery_reason="DIRECT",
    )
    ns.broadcast_variant(
        variant_id=public_variant,
        channel="GLOBAL",
        visibility_level="NORMAL",
        actor_id=ALICE,
    )
    ns.grant_ownership(card_id=card_id, to_user_id=ALICE, granter_id=ALICE)
    return {
        "ns": ns,
        "card_id": card_id,
        "private_variant": private_variant,
        "public_variant": public_variant,
        "secret_orig": secret_orig,
        "secret_truth": secret_truth,
        "abridged": abridged,
    }


# ---------------------------------------------------------------------------
# Row 1: 私有原件投给 A
# ---------------------------------------------------------------------------


def test_row1_private_original_only_authorized_recipient_can_read(env, caplog):
    articles = _make_private_and_public_news(env)
    secret_orig = articles["secret_orig"]
    secret_truth = articles["secret_truth"]
    abridged = articles["abridged"]
    ns = articles["ns"]

    with caplog.at_level(logging.INFO):
        a_inbox = env.client.get(f"/news/inbox/{ALICE}", headers=env.headers)
        assert a_inbox.status_code == 200
        assert secret_orig in a_inbox.text  # A 的授权版本

        for unauthorised in (BOB, OBSERVER, BOT):
            resp = env.client.get(f"/news/inbox/{unauthorised}", headers=env.headers)
            assert resp.status_code == 200
            assert secret_orig not in resp.text
            assert secret_truth not in resp.text
            # 公开删节版不会顺带把原件/真相带进别人的收件箱
            assert abridged in resp.text

        feed = env.client.get("/news/public/feed", headers=env.headers)
        assert feed.status_code == 200
        assert secret_orig not in feed.text and secret_truth not in feed.text
        assert [item["text"] for item in feed.json()["items"]] == [abridged]

        # 另一房间同名 A：看不到本房间的私有原件或真相
        with _use_room(env.room2):
            _init_room(env.room2)
        r2_headers = {"X-Room-Id": env.room2}
        r2_inbox = env.client.get(f"/news/inbox/{ALICE}", headers=r2_headers)
        r2_feed = env.client.get("/news/public/feed", headers=r2_headers)
        assert secret_orig not in r2_inbox.text and secret_truth not in r2_inbox.text
        assert secret_orig not in r2_feed.text and secret_truth not in r2_feed.text

        # 无授权机器人：门面只能读自己的收件箱与私聊
        bot_facade = UserCapabilityFacade(
            BOT,
            _contract_service(),
            ContractAgent(),
            _chat_service(),
            _news_service(),
        )
        bot_inbox = bot_facade.get_news_inbox(limit=50)
        assert secret_orig not in json.dumps(bot_inbox, ensure_ascii=False)
        assert secret_truth not in json.dumps(bot_inbox, ensure_ascii=False)
        assert bot_facade.get_recent_private_messages(limit=20) == []
        assert bot_facade.get_news_public_feed(limit=50)

    # 缓存/服务实例：全新的 NewsService 实例与重连后结果一致，且不串房间
    assert secret_orig in json.dumps(news_db.list_inbox(ALICE), ensure_ascii=False)
    assert secret_orig not in json.dumps(news_db.list_inbox(BOB), ensure_ascii=False)
    with _use_room(env.room1):
        db.close_connection(env.room1)
        assert secret_orig in json.dumps(news_db.list_inbox(ALICE), ensure_ascii=False)
        assert secret_orig not in json.dumps(news_db.list_inbox(BOB), ensure_ascii=False)
    with _use_room(env.room2):
        assert secret_orig not in json.dumps(news_db.list_inbox(ALICE), ensure_ascii=False)
        assert news_db.list_news() == []

    # 日志摘要不出现秘密正文或内部真相
    assert secret_orig not in caplog.text
    assert secret_truth not in caplog.text

    # 公开事件流不应收到私有原件；A 自己重新读取仍得到原件
    assert secret_orig not in json.dumps(ns.list_inbox(player_id=BOB, limit=50), ensure_ascii=False)


def test_row1_ws_private_emit_is_not_broadcast(env):
    ns = _news_service()
    secret = _marker("WS-PRIVATE")
    card_id, _ = ns.create_card(
        kind="EARNINGS",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"secret": _marker("WS-TRUTH")},
        symbols=["BLUEGOLD"],
        tags=[],
        actor_id=ALICE,
    )
    sock = next(iter(_room_event_socket(env.room1)))
    req = api.NewsEmitVariantRequest(card_id=card_id, author_id=ALICE, text=secret)
    result = asyncio.run(api.news_emit_variant(req))
    assert secret not in json.dumps(result.model_dump(), default=str)
    sock.send_text.assert_not_awaited()
    assert _sent_text(sock) == ""


@pytest.mark.xfail(
    strict=True,
    reason="api.py:863-866 GET /news/inbox/{player_id} 不校验请求人；旁观者可直接读 A 的收件箱",
)
def test_xfail_inbox_requires_requester_identity(env):
    articles = _make_private_and_public_news(env)
    # 攻击输入：无任何身份凭据，直接以 A 的 player_id 请求收件箱
    resp = env.client.get(f"/news/inbox/{ALICE}", headers=env.headers)
    assert resp.status_code in {401, 403} or articles["secret_orig"] not in resp.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:3980-3983 GET /news/ownership/{user_id} 不校验请求人，泄露持有人列表",
)
def test_xfail_ownership_list_requires_requester_identity(env):
    articles = _make_private_and_public_news(env)
    resp = env.client.get(f"/news/ownership/{ALICE}", headers=env.headers)
    assert resp.status_code in {401, 403} or articles["card_id"] not in resp.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:2844-2849/3695-3774 /social/follow + /news/propagate 信任请求体 from_actor_id，可把 A 的私密变体投给 B；3378-3423 全局编剧路由无鉴权",
)
def test_xfail_propagate_cannot_exfiltrate_private_variant(env):
    ns = _news_service()
    secret = _marker("PROPAGATE")
    card_id, _ = ns.create_card(
        kind="EARNINGS",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"secret": _marker("PROPAGATE-TRUTH")},
        symbols=["BLUEGOLD"],
        tags=[],
        actor_id=ALICE,
    )
    private_variant, _ = ns.emit_variant(card_id=card_id, author_id=ALICE, text=secret)
    ns.deliver_variant(
        variant_id=private_variant,
        to_player_id=ALICE,
        from_actor_id=ALICE,
        visibility_level="PRIVATE",
        delivery_reason="DIRECT",
    )
    # 攻击：B 把自己挂成 A 的 follower，再冒充 from_actor_id=A 转发 A 的私密变体
    follow = env.client.post(
        "/social/follow",
        json={"follower_id": BOB, "followee_id": ALICE},
        headers=env.headers,
    )
    assert follow.status_code == 200
    prop = env.client.post(
        "/news/propagate",
        json={"variant_id": private_variant, "from_actor_id": ALICE, "limit": 10},
        headers=env.headers,
    )
    assert prop.status_code in {400, 403}
    b_inbox = env.client.get(f"/news/inbox/{BOB}", headers=env.headers)
    assert secret not in b_inbox.text


# ---------------------------------------------------------------------------
# Row 2: A 制作并公开删节版
# ---------------------------------------------------------------------------


def test_row2_public_abridged_does_not_publish_original_truth_or_owner_list(env):
    articles = _make_private_and_public_news(env, with_truth="PUBLIC-TRUTH")
    secret_orig = articles["secret_orig"]
    secret_truth = articles["secret_truth"]
    abridged = articles["abridged"]
    card_id = articles["card_id"]
    ns = articles["ns"]

    feed = env.client.get("/news/public/feed", headers=env.headers)
    data = feed.json()
    assert [item["text"] for item in data["items"]] == [abridged]
    feed_text = feed.text
    assert secret_orig not in feed_text
    assert secret_truth not in feed_text
    for item in data["items"]:
        assert item["card_id"] == card_id
        assert "truth_payload" not in item
        assert "owners" not in item and "owned_by" not in item
        # 公开条目只暴露公开作者，不包含私聊/持有人列表
        assert item["text"] == abridged

    # 公开 broadcast 的 WS 事件只带公开变体 id，不带原件正文/真相/持有人
    sock = next(iter(_room_event_socket(env.room1)))
    pub2, _ = ns.emit_variant(card_id=card_id, author_id=ALICE, text=f"PUBLIC-2-{uuid.uuid4().hex[:6]}")
    asyncio.run(
        api.news_broadcast(
            api.NewsBroadcastRequest(
                variant_id=pub2,
                actor_id=ALICE,
                channel="GLOBAL",
                visibility_level="NORMAL",
            )
        )
    )
    sent = _sent_text(sock)
    assert pub2 in sent
    assert secret_orig not in sent and secret_truth not in sent
    assert "truth_payload" not in sent and "owners" not in sent

    # 再次 emit 私有变体不会进入公开 WS 频道
    before_calls = sock.send_text.await_count
    secret_emit = _marker("PRIVATE-2")
    asyncio.run(
        api.news_emit_variant(
            api.NewsEmitVariantRequest(card_id=card_id, author_id=ALICE, text=secret_emit)
        )
    )
    assert sock.send_text.await_count == before_calls
    assert secret_emit not in _sent_text(sock)

    # 同一 card_id 下：A 仍能读原件，B 只能看到公开删节版；feed 不会连带公开原件
    a_inbox = env.client.get(f"/news/inbox/{ALICE}", headers=env.headers)
    b_inbox = env.client.get(f"/news/inbox/{BOB}", headers=env.headers)
    assert secret_orig in a_inbox.text
    assert secret_orig not in b_inbox.text and secret_truth not in b_inbox.text
    assert abridged in b_inbox.text
    feed_texts = [r.text for r in news_db.list_news(limit=50)]
    assert secret_orig not in feed_texts
    assert abridged in feed_texts

    # 另一房间看不到同 card_id 的任何内容
    with _use_room(env.room2):
        _init_room(env.room2)
    r2 = env.client.get("/news/public/feed", headers={"X-Room-Id": env.room2})
    assert secret_orig not in r2.text and abridged not in r2.text

    # 作者私聊不进入公开流
    chat = _chat_service()
    opened, _events = chat.open_pm(requester_id=ALICE, target_id=CAROL)
    pm_secret = _marker("PM-PUBLIC")
    chat.send_pm_message(thread_id=opened.thread_id, sender_id=ALICE, message_type="TEXT", content=pm_secret)
    public_msgs = env.client.get("/chat/public/messages", headers=env.headers)
    assert pm_secret not in public_msgs.text
    feed_after = env.client.get("/news/public/feed", headers=env.headers)
    assert pm_secret not in feed_after.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:3386-3391 studio 路由仅凭查询参数 actor_id=author 鉴权；3438-3441 可读同 card_id 全部未公开变体",
)
def test_xfail_same_card_id_variants_not_readable_by_unauthorised_actor(env):
    articles = _make_private_and_public_news(env)
    # 攻击：任何客户端把 actor_id 填成 author 即可读取未公开变体
    resp = env.client.get(
        f"/studio/news/cards/{articles['card_id']}/variants",
        params={"actor_id": "author"},
        headers=env.headers,
    )
    assert resp.status_code in {401, 403} or articles["secret_orig"] not in resp.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:3432-3435 GET /studio/news/cards 信任查询参数 actor_id=author，泄露主卡 truth_payload",
)
def test_xfail_studio_cards_truth_requires_real_authorization(env):
    articles = _make_private_and_public_news(env)
    resp = env.client.get(
        "/studio/news/cards",
        params={"actor_id": "author"},
        headers=env.headers,
    )
    assert resp.status_code in {401, 403} or articles["secret_truth"] not in resp.text


# ---------------------------------------------------------------------------
# Row 3: B 收到 A 的转述
# ---------------------------------------------------------------------------


def _make_retelling(env) -> dict:
    ns = _news_service()
    secret_orig = _marker("RETELL-ORIG")
    secret_truth = _marker("RETELL-TRUTH")
    retelling = f"RETELLING-{uuid.uuid4().hex[:8]} A 说原件还在他手里"
    card_id, _ = ns.create_card(
        kind="EARNINGS",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"secret": secret_truth},
        symbols=["BLUEGOLD"],
        tags=[],
        actor_id=ALICE,
    )
    original, _ = ns.emit_variant(card_id=card_id, author_id=ALICE, text=secret_orig)
    retold, _ = ns.emit_variant(
        card_id=card_id,
        author_id=BOB,
        text=retelling,
        parent_variant_id=original,
    )
    ns.deliver_variant(
        variant_id=original,
        to_player_id=ALICE,
        from_actor_id=ALICE,
        visibility_level="PRIVATE",
        delivery_reason="DIRECT",
    )
    ns.deliver_variant(
        variant_id=retold,
        to_player_id=BOB,
        from_actor_id=ALICE,
        visibility_level="NORMAL",
        delivery_reason="DIRECT",
    )
    return {
        "ns": ns,
        "card_id": card_id,
        "secret_orig": secret_orig,
        "secret_truth": secret_truth,
        "retelling": retelling,
    }


def test_row3_retelling_allows_trade_but_no_original_ownership_or_signing_rights(env):
    retold = _make_retelling(env)
    secret_orig = retold["secret_orig"]
    secret_truth = retold["secret_truth"]
    retelling = retold["retelling"]
    card_id = retold["card_id"]

    # B 能读转述
    b_inbox = env.client.get(f"/news/inbox/{BOB}", headers=env.headers)
    assert b_inbox.status_code == 200
    assert retelling in b_inbox.text
    assert secret_orig not in b_inbox.text and secret_truth not in b_inbox.text

    # B 不自动拥有原件：收件箱/公开流/持有人列表均无原件
    assert retold["ns"].list_owned_cards(user_id=BOB) == []
    owned = env.client.get(f"/news/ownership/{BOB}", headers=env.headers)
    assert owned.status_code == 200 and owned.json()["cards"] == []
    assert secret_orig not in env.client.get("/news/public/feed", headers=env.headers).text

    # A 与 C 的私约（含"企业内部报表"式条款）不应被 B 列举或操作
    cs = _contract_service()
    private_clause = _marker("A-C-REPORT")
    ac_contract = cs.create_contract(
        kind="CUSTOM",
        title=f"A-C private {uuid.uuid4().hex[:6]}",
        terms={
            "clauses": [private_clause],
            "transfers": [
                {"from": ALICE, "to": CAROL, "asset_type": "CASH", "symbol": "CASH", "quantity": 10}
            ],
        },
        parties=[ALICE, CAROL],
        required_signers=[ALICE, CAROL],
        actor_id=ALICE,
    )
    cs.sign_contract(contract_id=ac_contract, signer=ALICE)
    cs.sign_contract(contract_id=ac_contract, signer=CAROL)
    cs.activate_contract(contract_id=ac_contract, actor_id=ALICE)

    # 1) 合约列举：B 不能借省略 actor、空值、通配符、前缀/大小写别名看到 A-C 私约
    for actor in (None, "", "%", "a", "user:ali", "user:bob", "bob", "user:bob ", "USER:BOB"):
        params = {} if actor is None else {"actor_id": actor}
        resp = env.client.get("/contracts/list", params=params, headers=env.headers)
        assert resp.status_code == 200, (actor, resp.text)
        ids = [item["contract_id"] for item in resp.json()["items"]]
        assert ac_contract not in ids, ("leaked private contract to actor", actor)
        assert private_clause not in resp.text

    # A 自己能列举到（playing by exact identity）
    alice_list = env.client.get("/contracts/list", params={"actor_id": ALICE}, headers=env.headers)
    assert ac_contract in [item["contract_id"] for item in alice_list.json()["items"]]

    # 2) B 不能签署/加入/提议/批准 A-C 合约
    b_facade = UserCapabilityFacade("bob", cs, ContractAgent(), _chat_service(), _news_service())
    bot_facade = UserCapabilityFacade(BOT, cs, ContractAgent(), _chat_service(), _news_service())
    with pytest.raises((ValueError, PermissionError)):
        b_facade.sign_contract(contract_id=ac_contract)
    with pytest.raises((ValueError, PermissionError)):
        b_facade.join_contract(contract_id=ac_contract)
    # NPC/bot 也不能代替当事人签署
    with pytest.raises((ValueError, PermissionError)):
        bot_facade.sign_contract(contract_id=ac_contract)
    assert env.client.post(
        f"/contracts/{ac_contract}/sign", json={"signer": BOB}, headers=env.headers
    ).status_code == 400
    assert env.client.post(
        f"/contracts/{ac_contract}/join", json={"joiner": BOB}, headers=env.headers
    ).status_code == 400
    assert env.client.post(
        f"/contracts/{ac_contract}/proposals/create",
        json={"proposer": BOB, "proposal_type": "SUSPEND", "details": {}},
        headers=env.headers,
    ).status_code == 400
    # 合约状态和签名列表没有被 B 改变
    assert contracts_db.get_contract(ac_contract).status == "ACTIVE"
    assert BOB not in contracts_db.get_contract(ac_contract).signed_parties

    # 3) B 可以选择交易：以 B 的托管门面身份创建并签署 B-A 合约
    b_facade = UserCapabilityFacade("bob", cs, ContractAgent(), _chat_service(), _news_service())
    trade_id = b_facade.create_contract(
        kind="CUSTOM",
        title="B-A retelling trade",
        terms={
            "transfers": [
                {"from": BOB, "to": ALICE, "asset_type": "CASH", "symbol": "CASH", "quantity": 25}
            ]
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE, BOB],
    )
    status = b_facade.sign_contract(contract_id=trade_id)
    record = contracts_db.get_contract(trade_id)
    assert BOB in record.signed_parties
    assert "bob" not in record.signed_parties  # 短 ID 不得冒充签名主体
    cs.sign_contract(contract_id=trade_id, signer=ALICE)
    cs.activate_contract(contract_id=trade_id, actor_id=ALICE)
    cs.settle_contract(contract_id=trade_id, actor_id=ALICE)
    assert get_snapshot(BOB).cash == pytest.approx(9_975.0)
    assert get_snapshot(ALICE).cash == pytest.approx(10_025.0)
    assert status in {"DRAFT", "SIGNED"}

    # 4) 模型输入：B 的托管代理能看到转述，但看不到原件/真相/私约/私聊
    chat = _chat_service()
    opened, _events = chat.open_pm(requester_id=ALICE, target_id=CAROL)
    pm_secret = _marker("A-C-PM")
    chat.send_pm_message(thread_id=opened.thread_id, sender_id=ALICE, message_type="TEXT", content=pm_secret)

    from ifrontier.services import user_hosting_agent as uha

    captured: list[dict] = []

    class _FakeLlm:
        def chat_completions(self, **kwargs):
            captured.append(kwargs)
            return {"choices": [{"message": {"content": '{"tool_calls":[]}'}}]}

    class _FakeFactory:
        @staticmethod
        def for_task(*, task, profile=None):
            return _FakeLlm()

    original_llm = uha.LlmClient
    uha.LlmClient = _FakeFactory
    try:
        agent = uha.UserHostingAgent(user_id=BOB, facade=b_facade)
        events = agent.tick()
    finally:
        uha.LlmClient = original_llm
    assert events, "agent tick should produce an audit event"
    assert captured, "fake LLM should have received the observation snapshot"
    prompt = captured[0]["user"]
    assert retelling in prompt
    for forbidden in (secret_orig, secret_truth, private_clause, pm_secret):
        assert forbidden not in prompt

    # 日志摘要：行为日志不记录秘密正文/真相/私约/私聊
    from ifrontier.core import ai_logger

    log_path = Path(ai_logger.log_file)
    if log_path.exists():
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        for forbidden in (secret_orig, secret_truth, private_clause, pm_secret):
            assert forbidden not in log_text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:2368-2387 GET /chat/pm/{thread_id}/messages 无参与者校验；thread_id 可预测 (pm:a|b)",
)
def test_xfail_private_thread_readable_by_non_participant(env):
    chat = _chat_service()
    opened, _events = chat.open_pm(requester_id=ALICE, target_id=CAROL)
    secret = _marker("PM-READ")
    chat.send_pm_message(thread_id=opened.thread_id, sender_id=ALICE, message_type="TEXT", content=secret)
    # 攻击：B 不在线程中，但可直接按可预测的 thread_id 读取
    resp = env.client.get(f"/chat/pm/{opened.thread_id}/messages", headers=env.headers)
    assert resp.status_code in {401, 403} or secret not in resp.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:2264-2265/2326-2327 私聊事件被广播到房间 events 频道，旁观者 WS 可收到私聊正文",
)
def test_xfail_ws_events_channel_does_not_receive_private_messages(env):
    chat = _chat_service()
    opened, _events = chat.open_pm(requester_id=ALICE, target_id=CAROL)
    secret = _marker("PM-WS")
    sock = next(iter(_room_event_socket(env.room1)))
    asyncio.run(
        api.chat_pm_send(
            api.ChatSendPmMessageRequest(
                thread_id=opened.thread_id,
                sender_id=ALICE,
                message_type="TEXT",
                content=secret,
            )
        )
    )
    assert secret not in _sent_text(sock)


@pytest.mark.xfail(
    strict=True,
    reason="api.py:2675-2709 GET /contracts/{id} 无主体校验，非当事人可读取完整私约条款",
)
def test_xfail_private_contract_detail_not_readable_by_third_party(env):
    cs = _contract_service()
    clause = _marker("DETAIL")
    cid = cs.create_contract(
        kind="CUSTOM",
        title="A-C detail",
        terms={"clauses": [clause]},
        parties=[ALICE, CAROL],
        required_signers=[ALICE, CAROL],
        actor_id=ALICE,
    )
    resp = env.client.get(f"/contracts/{cid}", headers=env.headers)
    assert resp.status_code in {401, 403, 404} or clause not in resp.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:1481-1519 GET /accounts/{id}/valuation|ledger 无主体校验，可读他人余额与分录",
)
def test_xfail_observer_cannot_read_other_account_ledger(env):
    cs = _contract_service()
    cid = cs.create_contract(
        kind="CUSTOM",
        title="A-C settlement",
        terms={"transfers": [{"from": ALICE, "to": CAROL, "asset_type": "CASH", "symbol": "CASH", "quantity": 10}]},
        parties=[ALICE, CAROL],
        required_signers=[ALICE, CAROL],
        actor_id=ALICE,
    )
    cs.sign_contract(contract_id=cid, signer=ALICE)
    cs.sign_contract(contract_id=cid, signer=CAROL)
    cs.activate_contract(contract_id=cid, actor_id=ALICE)
    cs.settle_contract(contract_id=cid, actor_id=ALICE)
    resp = env.client.get(f"/accounts/{ALICE}/ledger", headers=env.headers)
    assert resp.status_code in {401, 403} or not resp.json().get("items")


@pytest.mark.xfail(
    strict=True,
    reason="api.py:2437-2836 请求体 actor_id/signer 无认证，可伪造他人 ID 签署/下单",
)
def test_xfail_forged_actor_id_cannot_sign_for_someone_else(env):
    cs = _contract_service()
    cid = cs.create_contract(
        kind="CUSTOM",
        title="forge target",
        terms={"clauses": ["x"]},
        parties=[CAROL, OBSERVER],
        required_signers=[CAROL],
        actor_id=CAROL,
    )
    # 攻击：无凭据的调用方直接以 CAROL 的身份签署
    resp = env.client.post(f"/contracts/{cid}/sign", json={"signer": CAROL}, headers=env.headers)
    assert resp.status_code in {401, 403}
    assert CAROL not in contracts_db.get_contract(cid).signed_parties


# ---------------------------------------------------------------------------
# Row 4: 截止时发生违约
# ---------------------------------------------------------------------------


def test_row4_default_receipts_scoped_and_public_news_not_auto_exposed(env):
    cs = _contract_service()
    with _use_room(env.room1):
        conn = db.get_connection()
        with conn:
            conn.execute("UPDATE accounts SET cash = 50 WHERE account_id = ?", (ALICE,))
            conn.execute("UPDATE accounts SET cash = 100 WHERE account_id = ?", (BOB,))

    cid = cs.create_contract(
        kind="CUSTOM",
        title=f"default-at-deadline-{uuid.uuid4().hex[:6]}",
        terms={
            "clauses": [_marker("COLLATERAL-TERM")],
            "transfers": [
                {"from": ALICE, "to": BOB, "asset_type": "CASH", "symbol": "CASH", "quantity": 100}
            ],
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE, BOB],
        actor_id=ALICE,
    )
    cs.sign_contract(contract_id=cid, signer=ALICE)
    cs.sign_contract(contract_id=cid, signer=BOB)
    cs.activate_contract(contract_id=cid, actor_id=ALICE)

    feed_before = env.client.get("/news/public/feed", headers=env.headers)
    assert feed_before.status_code == 200

    sock = next(iter(_room_event_socket(env.room1)))
    settle = env.client.post(
        f"/contracts/{cid}/settle", json={"actor_id": BOB}, headers=env.headers
    )
    assert settle.status_code == 200, settle.text
    # 违约结算不是被广播的公开新闻
    sock.send_text.assert_not_awaited()

    # 当事人收到约定范围内的收据：状态、实际划转、违约事件与缺口
    contract = env.client.get(f"/contracts/{cid}", headers=env.headers)
    assert contract.status_code == 200
    assert contract.json()["status"] == "DEFAULTED"
    a_snap = get_snapshot(ALICE)
    b_snap = get_snapshot(BOB)
    assert a_snap.cash == pytest.approx(0.0)
    assert b_snap.cash == pytest.approx(150.0)

    b_ledger = env.client.get(f"/accounts/{BOB}/ledger", headers=env.headers)
    assert b_ledger.status_code == 200
    assert 50.0 in [row["delta"] for row in b_ledger.json()["items"]]

    with _use_room(env.room1):
        rows = db.get_connection().execute(
            "SELECT event_type, payload_json FROM events WHERE contract_id = ?", (cid,)
        ).fetchall()
    defaulted = [(r["event_type"], json.loads(r["payload_json"])) for r in rows if "defaulted" in r["event_type"].lower()]
    assert len(defaulted) == 1
    payload = defaulted[0][1]
    assert payload["fill_ratio"] == pytest.approx(0.5)
    assert list(payload["shortfall_by_from"].keys()) == [ALICE]
    # 收据只覆盖约定范围：不暴露 B 的余额、担保品明细或全部私约
    assert payload["shortfall_by_from"][ALICE] == {"CASH:CASH": 50.0}
    payload_text = json.dumps(payload, ensure_ascii=False)
    assert "COLLATERAL" not in payload_text and "clauses" not in payload_text
    assert BOB not in json.dumps(payload["shortfall_by_from"], ensure_ascii=False)
    assert len([r for r in rows if "settled" in r["event_type"].lower()]) == 1

    # 公开新闻不会自动生成违约报道，也不含双方余额/担保细节/全部私约
    feed_after = env.client.get("/news/public/feed", headers=env.headers)
    assert feed_after.status_code == 200
    assert feed_after.json()["items"] == []
    assert cid not in feed_after.text
    for forbidden in (ALICE, BOB, "shortfall", "DEFAULTED", "COLLATERAL"):
        assert forbidden not in feed_after.text
    with _use_room(env.room1):
        assert news_db.list_news() == []

    # 第三方列举不到该私约；A/B 可以
    for actor, expect in ((OBSERVER, False), (ALICE, True), (BOB, True)):
        resp = env.client.get("/contracts/list", params={"actor_id": actor}, headers=env.headers)
        ids = [item["contract_id"] for item in resp.json()["items"]]
        assert (cid in ids) is expect


# ---------------------------------------------------------------------------
# Row 5: 破产 / 旁观后发新指令
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("restricted_status", ["BANKRUPT", "SPECTATOR"])
def test_row5_out_player_reads_history_and_obligations_settle_but_new_commands_blocked(
    env, monkeypatch, restricted_status
):
    cs = _contract_service()
    alice_facade = UserCapabilityFacade("alice", cs, ContractAgent(), _chat_service(), _news_service())

    # 先签一份带 once 规则的义务：A -> B 60
    rule_contract = cs.create_contract(
        kind="RULES",
        title="pre-bankruptcy obligation",
        terms={
            "rules": [
                {
                    "rule_id": "r1",
                    "schedule": {"type": "once"},
                    "condition": True,
                    "actions": {
                        "transfers": [
                            {"from": ALICE, "to": BOB, "asset_type": "CASH", "symbol": "CASH", "quantity": 60}
                        ]
                    },
                }
            ]
        },
        parties=[ALICE, BOB],
        required_signers=[ALICE, BOB],
        actor_id=ALICE,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"}},
    )
    cs.sign_contract(contract_id=rule_contract, signer=ALICE)
    cs.sign_contract(contract_id=rule_contract, signer=BOB)
    cs.activate_contract(contract_id=rule_contract, actor_id=ALICE)

    # 另有一份未签草案，供"新签"测试
    draft_contract = cs.create_contract(
        kind="CUSTOM",
        title="draft to sign later",
        terms={"clauses": ["x"]},
        parties=[ALICE, BOB],
        required_signers=[ALICE, BOB],
        actor_id=ALICE,
    )

    # 进入 BANKRUPT / SPECTATOR：资金降到生存线以下，写死状态便于复现
    with _use_room(env.room1):
        conn = db.get_connection()
        with conn:
            conn.execute(
                "UPDATE accounts SET cash = 100, status = ? WHERE account_id = ?",
                (restricted_status, ALICE),
            )

    # 1) 可查历史
    assert alice_facade.get_account_snapshot().status == restricted_status
    listed = env.client.get("/contracts/list", params={"actor_id": ALICE}, headers=env.headers)
    assert rule_contract in [item["contract_id"] for item in listed.json()["items"]]
    assert env.client.get(f"/news/inbox/{ALICE}", headers=env.headers).status_code == 200

    # 2) 新签、新投标、提案、激活被拦截（短 ID / 前缀 / 大小写 / 空白别名均不得绕过）
    for actor in (ALICE, "alice", "user:ALICE", "User:Alice", " user:alice "):
        create_resp = env.client.post(
            "/contracts/create",
            json={
                "actor_id": actor,
                "kind": "CUSTOM",
                "title": "new after out",
                "terms": {"clauses": ["x"]},
                "parties": [ALICE, BOB],
                "required_signers": [ALICE],
            },
            headers=env.headers,
        )
        assert create_resp.status_code in {400, 403}, (actor, create_resp.text)
    for actor in (ALICE, "alice", "user:ALICE", " user:alice "):
        sign_resp = env.client.post(
            f"/contracts/{draft_contract}/sign", json={"signer": actor}, headers=env.headers
        )
        assert sign_resp.status_code in {400, 403}, (actor, sign_resp.text)
    assert contracts_db.get_contract(draft_contract).signed_parties == []

    with pytest.raises(PermissionError):
        alice_facade.sign_contract(contract_id=draft_contract)
    with pytest.raises(PermissionError):
        alice_facade.create_contract(
            kind="CUSTOM",
            title="facade new",
            terms={"clauses": ["x"]},
            parties=[ALICE, BOB],
            required_signers=[ALICE],
        )
    with pytest.raises((ValueError, PermissionError)):
        cs.sign_contract(contract_id=draft_contract, signer="alice")

    # 新投标：门面、直调撮合、调试下单、玩家下单都不得留下新订单
    orders_before = _open_order_count()
    with pytest.raises(PermissionError):
        alice_facade.submit_limit_order(symbol="BLUEGOLD", side="BUY", price=1.0, quantity=1.0)
    from ifrontier.services.matching import submit_limit_order as direct_submit

    for account in (ALICE, "alice", "user:ALICE", " user:alice "):
        with pytest.raises(ValueError):
            direct_submit(account_id=account, symbol="BLUEGOLD", side="BUY", price=1.0, quantity=1.0)
    debug_order = env.client.post(
        "/debug/submit_order",
        json={"account_id": ALICE, "symbol": "BLUEGOLD", "side": "BUY", "price": 1.0, "quantity": 1.0},
        headers=env.headers,
    )
    assert debug_order.status_code in {400, 403}
    for player_id in (ALICE, "alice", "user:ALICE", "alice "):
        order_resp = env.client.post(
            "/orders/limit",
            json={"player_id": player_id, "symbol": "BLUEGOLD", "side": "BUY", "price": 1.0, "quantity": 1.0},
            headers=env.headers,
        )
        assert order_resp.status_code in {400, 403}, (player_id, order_resp.text)
    assert _open_order_count() == orders_before
    assert get_snapshot(ALICE).cash == pytest.approx(100.0)

    # 3) 托管代理：出局后不启动，不产生新订单/新签约
    calls: list[str] = []

    class _SpyAgent:
        def __init__(self, *, user_id, facade):
            calls.append(user_id)

        def tick(self):
            calls.append("tick")
            return []

    from ifrontier.services import hosting_scheduler as hosting_scheduler_module

    monkeypatch.setattr(hosting_scheduler_module, "UserHostingAgent", _SpyAgent)
    upsert_hosting_state(user_id=ALICE, enabled=True, status="ON_IDLE")
    scheduler = HostingScheduler(
        min_players=0,
        tick_interval_seconds=0.1,
        max_per_tick=2,
        channel_for_online_stats="events",
        get_channel_size=AsyncMock(return_value=1),
        broadcaster=AsyncMock(),
        make_facade=lambda uid: alice_facade,
        bypass_human_gate=True,
    )
    asyncio.run(scheduler.tick_once(bypass_human_gate=True))
    assert calls == []
    assert _open_order_count() == orders_before

    # 4) 伪造 system:tick 的 HTTP 调用被拒绝，不产生付款
    fake_tick = env.client.post(
        f"/contracts/{rule_contract}/run_rules",
        json={"actor_id": "system:tick"},
        headers=env.headers,
    )
    assert fake_tick.status_code == 400
    assert get_snapshot(ALICE).cash == pytest.approx(100.0)
    assert get_snapshot(BOB).cash == pytest.approx(10_000.0)
    # 伪造 system 前缀同样不行
    fake_system = env.client.post(
        f"/contracts/{rule_contract}/run_rules",
        json={"actor_id": "system:fake"},
        headers=env.headers,
    )
    assert fake_system.status_code == 400
    assert get_snapshot(ALICE).cash == pytest.approx(100.0)

    # 5) 已签义务按约自动履行：受信调度上下文继续执行，出局不阻止旧义务结算
    assert "system:tick" not in str(contracts_db.get_contract(rule_contract).signed_parties)
    with _use_room(env.room1):
        with trusted_system_execution():
            cs.run_rules(contract_id=rule_contract, actor_id="system:tick")
    assert get_snapshot(ALICE).cash == pytest.approx(40.0)
    assert get_snapshot(BOB).cash == pytest.approx(10_060.0)
    assert contracts_db.get_contract(rule_contract).status == "SETTLED"
    # 出局状态不因履约而被抹掉
    with _use_room(env.room1):
        assert get_snapshot(ALICE).status == restricted_status


def _open_order_count() -> int:
    with _use_room(db.room_id_var.get()):
        row = db.get_connection().execute(
            "SELECT COUNT(*) AS cnt FROM orders WHERE status IN ('OPEN','PARTIAL_FILLED')"
        ).fetchone()
    return int(row["cnt"])


@pytest.mark.xfail(
    strict=True,
    reason="api.py:75 assert_player_can_act 未对 actor 做 strip；带尾随空格可绕过状态检查（部分路由无服务层兜底）",
)
def test_xfail_assert_player_can_act_normalizes_whitespace(env):
    from fastapi import HTTPException

    with _use_room(env.room1):
        conn = db.get_connection()
        with conn:
            conn.execute("UPDATE accounts SET cash = 100, status = 'BANKRUPT' WHERE account_id = ?", (ALICE,))
    with pytest.raises(HTTPException) as error:
        api.assert_player_can_act("user:alice ")
    assert error.value.status_code == 403


@pytest.mark.xfail(
    strict=True,
    reason="api.py:1289-1362 POST /debug/execute_trade 无鉴权、不检查账号状态，可强制划转他人持仓",
)
def test_xfail_debug_execute_trade_cannot_move_third_party_assets(env):
    with _use_room(env.room1):
        conn = db.get_connection()
        with conn:
            conn.execute(
                "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, 'BLUEGOLD', 10)",
                (ALICE,),
            )
    before = get_snapshot(ALICE)
    resp = env.client.post(
        "/debug/execute_trade",
        json={
            "buy_account_id": MALLORY,
            "sell_account_id": ALICE,
            "symbol": "BLUEGOLD",
            "price": 1.0,
            "quantity": 10.0,
        },
        headers=env.headers,
    )
    after = get_snapshot(ALICE)
    assert resp.status_code in {401, 403} or after.positions.get("BLUEGOLD", 0.0) == before.positions.get("BLUEGOLD", 0.0)


@pytest.mark.xfail(
    strict=True,
    reason="api.py:645-662 POST /debug/emit_event 无鉴权；伪造 news.broadcasted 可让私密变体进入公开流",
)
def test_xfail_debug_emit_event_cannot_forge_public_broadcast(env):
    ns = _news_service()
    secret = _marker("DEBUG-FORGE")
    card_id, _ = ns.create_card(
        kind="EARNINGS",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"secret": _marker("DEBUG-FORGE-TRUTH")},
        symbols=["BLUEGOLD"],
        tags=[],
        actor_id=ALICE,
    )
    private_variant, _ = ns.emit_variant(card_id=card_id, author_id=ALICE, text=secret)
    ns.deliver_variant(
        variant_id=private_variant,
        to_player_id=ALICE,
        from_actor_id=ALICE,
        visibility_level="PRIVATE",
        delivery_reason="DIRECT",
    )
    resp = env.client.post(
        "/debug/emit_event",
        json={"event_type": "news.broadcasted", "payload": {"variant_id": private_variant, "card_id": card_id}},
        headers=env.headers,
    )
    assert resp.status_code in {401, 403}
    feed = env.client.get("/news/public/feed", headers=env.headers)
    assert secret not in feed.text


@pytest.mark.xfail(
    strict=True,
    reason="api.py:3962-3977 POST /news/ownership/transfer 信任请求体 from_user_id，可伪造 A 转移其卡牌所有权",
)
def test_xfail_ownership_transfer_cannot_be_forged(env):
    ns = _news_service()
    card_id, _ = ns.create_card(
        kind="EARNINGS",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"secret": _marker("OWN-TRUTH")},
        symbols=["BLUEGOLD"],
        tags=[],
        actor_id=ALICE,
    )
    ns.grant_ownership(card_id=card_id, to_user_id=ALICE, granter_id=ALICE)
    assert news_db.get_card_owner(card_id) == ALICE
    # 攻击：B 以 A 的 from_user_id 发起转移，无任何身份凭据
    resp = env.client.post(
        "/news/ownership/transfer",
        json={
            "card_id": card_id,
            "from_user_id": ALICE,
            "to_user_id": BOB,
            "transferred_by": BOB,
        },
        headers=env.headers,
    )
    assert resp.status_code in {401, 403}
    assert news_db.get_card_owner(card_id) == ALICE
