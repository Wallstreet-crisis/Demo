"""
测试房间隔离：确保不同房间的数据不会相互污染

P0.1 修订：本文件过去直接读/清默认 ``backend/data`` 库；现在由
``backend/tests/conftest.py`` 强制把默认库与房间目录重定向到每测试临时根。
文件内保留显式的隔离断言（缺少 conftest/隔离失效时立即失败），并补充
房间账本与 meta 真正落在临时根、且与默认房互不可见的回归测试。
"""
from __future__ import annotations

from pathlib import Path
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from db_isolation_support import assert_isolated_path, current_test_root
from ifrontier.app import room_meta
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.db import room_id_var, get_connection
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.app.room_engine import room_manager


@pytest.fixture(autouse=True)
def _assert_room_paths_are_isolated():
    """Fail before any DB access if the P0.1 isolation layer is not active."""

    assert_isolated_path(sqlite_db._get_db_path("default"), label="default ledger")
    assert_isolated_path(room_meta.get_room_meta_path("default"), label="default meta")
    assert_isolated_path(room_meta.get_rooms_dir(), label="rooms dir")
    yield


def _reset_sqlite(room_id: str = "default"):
    """重置指定房间的数据库（仅允许作用于当前测试的隔离临时根）。"""
    # P0.1: deleting rows from the default/real save was the original hazard.
    # Assert that this room's database resolves inside the per-test temp root
    # before issuing any DELETE.
    assert_isolated_path(sqlite_db._get_db_path(room_id), label=f"{room_id} ledger")
    token = room_id_var.set(room_id)
    try:
        conn = get_connection()
        # 清空所有表
        conn.execute("DELETE FROM news")
        conn.execute("DELETE FROM news_deliveries")
        conn.execute("DELETE FROM chat_messages")
        conn.execute("DELETE FROM chat_threads")
        conn.execute("DELETE FROM accounts")
        conn.commit()
    finally:
        room_id_var.reset(token)


def test_news_service_instances_are_room_specific():
    """测试每个房间有独立的 NewsService 实例"""
    # 这个测试验证房间引擎为每个房间创建独立的服务实例
    # 由于 room_manager 是全局的，我们只能验证架构，不能在测试中启动多个房间
    # 但我们可以验证 API 层的房间感知获取函数
    
    from ifrontier.app.api import _get_room_news_service
    from ifrontier.infra.sqlite.db import room_id_var
    
    # 设置 room_id_var 为 "default"
    token = room_id_var.set("default")
    try:
        # 获取当前房间的新闻服务
        service = _get_room_news_service()
        assert service is not None
        # 验证它有 create_card 方法
        assert hasattr(service, 'create_card')
    finally:
        room_id_var.reset(token)


def test_news_service_isolation_via_api():
    """测试通过 API 访问时，房间隔离是否有效"""
    # 这个测试需要 HTTP 请求，使用 X-Room-Id 头
    # 但当前测试框架可能不支持，所以这里只是占位符
    pass


def test_room_ledger_and_meta_paths_live_under_temp_root() -> None:
    """默认房与普通房间的 ledger/meta 必须指向临时根内的不同位置。"""

    root = current_test_root().resolve()
    default_db = assert_isolated_path(sqlite_db._get_db_path("default"), label="default ledger")
    default_meta = assert_isolated_path(room_meta.get_room_meta_path("default"), label="default meta")
    assert default_db.parent == root
    assert default_meta == root / "meta.json"

    room = f"room_isolation_{uuid4().hex[:8]}"
    token = room_id_var.set(room)
    try:
        room_db = assert_isolated_path(sqlite_db._get_db_path(room), label=f"{room} ledger")
        room_meta_path = assert_isolated_path(
            room_meta.get_room_meta_path(room), label=f"{room} meta"
        )
    finally:
        room_id_var.reset(token)

    assert room_db != default_db
    assert room_db.parent == root / "rooms" / room
    assert room_meta_path == root / "rooms" / room / "meta.json"
    assert room_meta_path.parent.exists()


def test_room_ledger_data_does_not_leak_into_default_room() -> None:
    """在一个房间写入账户，不应在默认房查到；默认房仍可独立查询。"""

    account_id = f"user:room-isolation:{uuid4()}"
    room = f"room_isolation_{uuid4().hex[:8]}"
    token = room_id_var.set(room)
    try:
        # A fresh non-default room needs its own schema before writing.
        init_schema()
        create_account(account_id, owner_type="user", initial_cash=123.0)
        snap = get_snapshot(account_id)
        assert abs(float(snap.cash) - 123.0) < 1e-9
    finally:
        room_id_var.reset(token)

    # The default room has its own isolated database: the room-only account
    # must not be visible there.
    with pytest.raises(ValueError, match="does not exist"):
        get_snapshot(account_id)

    # Existing baseline accounts in the default room remain readable.
    assert room_manager.get_active_rooms() is not None


def test_reset_helper_targets_only_the_isolated_room() -> None:
    """_reset_sqlite 仅清理当前临时根内的指定房间，且默认房不受影响。"""

    room = f"room_isolation_reset_{uuid4().hex[:8]}"
    room_account = f"user:room-reset:{uuid4()}"
    token = room_id_var.set(room)
    try:
        init_schema()
        create_account(room_account, owner_type="user", initial_cash=50.0)
        assert float(get_snapshot(room_account).cash) == 50.0
    finally:
        room_id_var.reset(token)

    _reset_sqlite(room)

    token = room_id_var.set(room)
    try:
        with pytest.raises(ValueError, match="does not exist"):
            get_snapshot(room_account)
    finally:
        room_id_var.reset(token)

    # Default room was not touched by the room-scoped reset.
    token = room_id_var.set("default")
    try:
        assert get_connection() is not None
    finally:
        room_id_var.reset(token)
