from __future__ import annotations

import sqlite3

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
from ifrontier.infra.sqlite.idempotency import init_idempotency_schema
from ifrontier.infra.sqlite.market import init_market_schema
from ifrontier.infra.sqlite.news import init_news_schema, init_news_relationships_schema
from ifrontier.infra.sqlite.news_chain import init_news_chain_schema
from ifrontier.infra.sqlite.news_evidence import init_news_evidence_schema
from ifrontier.infra.sqlite.news_issuance import init_news_issuance_schema
from ifrontier.infra.sqlite.news_market import init_news_market_schema
from ifrontier.infra.sqlite.orders import init_order_schema
from ifrontier.infra.sqlite.settings import init_settings_schema
from ifrontier.infra.sqlite.securities import init_securities_schema, load_securities_pool_from_env
from ifrontier.infra.sqlite.companies import init_company_schema
from ifrontier.infra.sqlite.attestations import init_attestation_schema
from ifrontier.infra.sqlite.world_facts import init_world_facts_schema
from ifrontier.infra.sqlite.world_plot_instances import init_world_plot_instances_schema
from ifrontier.services.market_reaction_trace import (
    init_market_reaction_trace_schema,
)


def _init_explanation_read_indexes(conn) -> None:
    """Additive, idempotent indexes used only by read-only explanations.

    No table data, history or write semantics change: these are ordinary
    ``CREATE INDEX IF NOT EXISTS`` statements, so old rooms pick them up on
    the next ``init_schema()`` call.  Every read path keeps a plain-SQL scan
    fallback, so a room whose indexes are missing (or a SQLite build without
    JSON functions) still returns exactly the same explanation.

    * ``events``: ``explain_settlement_event`` and the account-period economic
      time map look up ``payload_json.settlement_event_id``.  The expression
      index maps the JSON value to the same text that the legacy
      ``str(payload[...])`` comparison used, and its partial WHERE clause
      excludes missing/invalid JSON so malformed rows never break index
      maintenance.
    * ``right_events``: account-period rights list events where the account is
      in ``from_holder/to_holder/holder_id/actor_id``.  The four normalised
      expression indexes let the OR lookup use SQLite's multi-index OR.
      ``idx_right_events_non_ascii`` marks rows whose holder fields contain
      characters outside printable ASCII (or non-space whitespace); the read
      path falls back to a full scan when such rows exist so Python's Unicode
      ``strip()/lower()`` semantics are preserved exactly.
    * ``contracts``: the account report counts malformed/non-list party JSON
      (``parse_errors``) and the account-period helpers read contracts that
      mention one account.  The partial parse-error index keeps that count
      cheap in normal rooms; ``idx_contracts_party_json_escaped`` marks party
      JSON containing JSON escapes (``\\uXXXX`` etc.), where the raw-text
      candidate prefilter could miss a decoded match, triggering a full-scan
      fallback for exact parity.
    """

    statements = (
        (
            "idx_events_settlement_event_id",
            "CREATE INDEX IF NOT EXISTS idx_events_settlement_event_id "
            "ON events(CAST(json_extract(payload_json, '$.settlement_event_id') AS TEXT)) "
            "WHERE json_valid(payload_json) "
            "AND json_extract(payload_json, '$.settlement_event_id') IS NOT NULL",
        ),
        (
            "idx_right_events_from_holder_norm",
            "CREATE INDEX IF NOT EXISTS idx_right_events_from_holder_norm "
            "ON right_events(lower(trim(COALESCE(from_holder, ''))))",
        ),
        (
            "idx_right_events_to_holder_norm",
            "CREATE INDEX IF NOT EXISTS idx_right_events_to_holder_norm "
            "ON right_events(lower(trim(COALESCE(to_holder, ''))))",
        ),
        (
            "idx_right_events_holder_id_norm",
            "CREATE INDEX IF NOT EXISTS idx_right_events_holder_id_norm "
            "ON right_events(lower(trim(COALESCE(holder_id, ''))))",
        ),
        (
            "idx_right_events_actor_id_norm",
            "CREATE INDEX IF NOT EXISTS idx_right_events_actor_id_norm "
            "ON right_events(lower(trim(COALESCE(actor_id, ''))))",
        ),
        (
            "idx_right_events_non_ascii",
            "CREATE INDEX IF NOT EXISTS idx_right_events_non_ascii "
            "ON right_events(credential_id) WHERE "
            "(from_holder IS NOT NULL AND trim(from_holder) GLOB '*[^ -~]*') "
            "OR (to_holder IS NOT NULL AND trim(to_holder) GLOB '*[^ -~]*') "
            "OR (holder_id IS NOT NULL AND trim(holder_id) GLOB '*[^ -~]*') "
            "OR (actor_id IS NOT NULL AND trim(actor_id) GLOB '*[^ -~]*')",
        ),
        (
            "idx_contracts_party_json_errors",
            "CREATE INDEX IF NOT EXISTS idx_contracts_party_json_errors "
            "ON contracts(contract_id) WHERE "
            "(parties_json IS NOT NULL AND parties_json <> '' AND "
            "CASE WHEN json_valid(parties_json) = 0 THEN 1 "
            "WHEN json_type(parties_json) <> 'array' THEN 1 ELSE 0 END = 1) "
            "OR (signed_parties_json IS NOT NULL AND signed_parties_json <> '' AND "
            "CASE WHEN json_valid(signed_parties_json) = 0 THEN 1 "
            "WHEN json_type(signed_parties_json) <> 'array' THEN 1 ELSE 0 END = 1) "
            "OR (invited_parties_json IS NOT NULL AND invited_parties_json <> '' AND "
            "CASE WHEN json_valid(invited_parties_json) = 0 THEN 1 "
            "WHEN json_type(invited_parties_json) <> 'array' THEN 1 ELSE 0 END = 1) "
            "OR (required_signers_json IS NOT NULL AND required_signers_json <> '' AND "
            "CASE WHEN json_valid(required_signers_json) = 0 THEN 1 "
            "WHEN json_type(required_signers_json) <> 'array' THEN 1 ELSE 0 END = 1)",
        ),
        (
            "idx_contracts_party_json_escaped",
            "CREATE INDEX IF NOT EXISTS idx_contracts_party_json_escaped "
            "ON contracts(contract_id) WHERE "
            "instr(parties_json, char(92)) > 0 "
            "OR instr(signed_parties_json, char(92)) > 0 "
            "OR instr(invited_parties_json, char(92)) > 0 "
            "OR instr(required_signers_json, char(92)) > 0",
        ),
    )
    for name, sql in statements:
        try:
            conn.execute(sql)
        except sqlite3.Error as exc:  # e.g. JSON1 unavailable or an old table shape
            _log.warning("Explanation read index %s not created: %s", name, exc)
    conn.commit()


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
    init_news_market_schema()
    init_news_issuance_schema()
    # Recurring world-event instances (world-war#1, world-war#2 ...) and
    # exclusive outcome groups.  Read paths must never create these tables.
    init_world_plot_instances_schema()
    init_market_reaction_trace_schema()

    # 新闻链条存储
    init_news_chain_schema()

    # 认证/情报证据/世界事实/幂等：显式建表，事务外补齐旧房缺表与缺索引。
    # 这些模块的懒初始化入口在事务内遇到缺表会明确拒绝而非提前提交调用方事务，
    # 因此正式开房（RoomEngine.initialize_db -> init_schema）必须先预建。
    init_attestation_schema()
    init_news_evidence_schema()
    init_world_facts_schema()
    init_idempotency_schema()

    # 只读经济解释的辅助索引（幂等；旧库在下次 init_schema 时补齐）
    _init_explanation_read_indexes(conn)
