from __future__ import annotations

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite.bots import init_bot_accounts
from ifrontier.infra.sqlite.auth import init_auth_schema
from ifrontier.infra.sqlite.rights import init_rights_schema

_log = get_logger(__name__)
from ifrontier.infra.sqlite.chat import init_chat_schema
from ifrontier.infra.sqlite.contract_agent import init_contract_agent_schema
from ifrontier.infra.sqlite.contracts import init_contracts_schema
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import init_event_store_schema
from ifrontier.infra.sqlite.hosting import init_hosting_schema
from ifrontier.infra.sqlite.market import init_market_schema
from ifrontier.infra.sqlite.news import init_news_schema, init_news_relationships_schema
from ifrontier.infra.sqlite.news_chain import init_news_chain_schema
from ifrontier.infra.sqlite.orders import init_order_schema
from ifrontier.infra.sqlite.settings import init_settings_schema
from ifrontier.infra.sqlite.securities import init_securities_schema, load_securities_pool_from_env
from ifrontier.infra.sqlite.companies import init_company_schema


def init_schema() -> None:
    conn = get_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            owner_type TEXT NOT NULL,
            caste_id TEXT,
            cash REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            total_valuation REAL NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS positions (
            account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            quantity REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (account_id, symbol),
            FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            symbol TEXT NOT NULL,
            delta REAL NOT NULL,
            event_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        );

        -- Read-only explanation paths look up ledger rows by settlement/event
        -- id (WHERE event_id = ?) and by account (WHERE account_id = ?).
        -- Additive, idempotent indexes only: no table data, history or
        -- permissions are changed; old rooms get them on the next
        -- init_schema() call.
        CREATE INDEX IF NOT EXISTS idx_ledger_entries_event_id
            ON ledger_entries(event_id);
        CREATE INDEX IF NOT EXISTS idx_ledger_entries_account_id
            ON ledger_entries(account_id);

        CREATE TABLE IF NOT EXISTS game_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )

    # 迁移逻辑：确保 accounts 表包含 caste_id 字段
    cur.execute("PRAGMA table_info(accounts)")
    columns = [row[1] for row in cur.fetchall()]
    if "caste_id" not in columns:
        try:
            cur.execute("ALTER TABLE accounts ADD COLUMN caste_id TEXT")
            conn.commit()
            _log.info("Migrated accounts table: added caste_id column")
        except Exception as e:
            _log.warning("Migration failed (caste_id): %s", e)

    if "status" not in columns:
        try:
            cur.execute("ALTER TABLE accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE'")
            conn.commit()
            _log.info("Migrated accounts table: added status column")
        except Exception as e:
            _log.warning("Migration failed (status): %s", e)

    if "total_valuation" not in columns:
        try:
            cur.execute("ALTER TABLE accounts ADD COLUMN total_valuation REAL NOT NULL DEFAULT 0")
            conn.commit()
            _log.info("Migrated accounts table: added total_valuation column")
        except Exception as e:
            _log.warning("Migration failed (total_valuation): %s", e)

    # 订单簿（LIMIT 订单入簿，MARKET 订单由撮合引擎吃单实现）
    init_order_schema()

    # 市场成交记录/价格序列（用于 K 线等）
    # 必须在 init_securities_schema 之前，因为后者会记录创世交易
    init_market_schema()

    init_securities_schema()
    load_securities_pool_from_env()
    init_company_schema()

    init_contract_agent_schema()

    init_auth_schema()

    init_rights_schema()

    init_chat_schema()

    init_hosting_schema()

    init_settings_schema()

    # Bot 入局资产（机构/散户代表群），只在创世阶段写入，之后交易严格走账本
    init_bot_accounts()

    # Event Store（事件溯源）
    init_event_store_schema()

    # 合约存储
    init_contracts_schema()

    # 新闻存储
    init_news_schema()
    init_news_relationships_schema()

    # 新闻链条存储
    init_news_chain_schema()
