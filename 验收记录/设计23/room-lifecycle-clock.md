# 正式房间验收记录：room-lifecycle-clock

- 房间：`clock-097d63aa57`（隔离临时目录）
- 生成时间：2026-12-17T13:20:57.231777+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | system | system | 暂停房间时钟，现实时间 +600s | POST /admin/clock/pause | paused=True, logical=09:00:00 unchanged |  |
| 2 | 2026-12-17T09:00:10+00:00 | system | system | 恢复时钟，现实时间到 +610s | POST /admin/clock/resume | paused=False, logical=09:00:10（不补算冻结期） |  |
| 3 | 2026-12-17T09:00:50+00:00 | system | system | 调速到 4x 后现实时间 +10s | POST /admin/clock/speed | logical=09:00:50（10s 逻辑 + 10s 现实×4） |  |
| 4 | 2026-12-17T09:00:50+00:00 | system | system | 暂停中重启服务（停房 + 重建 TestClient + /rooms/{id}/activate） | env.restart_server() -> POST /rooms/{id}/close + POST /rooms/{id}/activate | paused=True, speed=4x, logical=09:00:50 持久化 |  |
| 5 | 2026-12-17T09:01:30+00:00 | system | system | 重启后暂停跨现实时间保持冻结，再恢复并现实 +10s | POST /admin/clock/resume | logical=09:01:30（50s + 10s×4） |  |
| 6 | 2026-12-17T09:01:40+00:00 | system | system | 切回 1x 并现实 +10s | POST /admin/clock/speed | logical=09:01:40（连续，不倒退） |  |

## 账本与账户（真实 SQLite）

| 账户 | 类型 | 现金 |
|---|---|---|
| bot:inst:1 | bot_institution | 100000000.0 |
| bot:inst:2 | bot_institution | 100000000.0 |
| bot:inst:3 | bot_institution | 50000000.0 |
| bot:ret:1 | bot_retail | 2000000.0 |
| bot:ret:10 | bot_retail | 2000000.0 |
| bot:ret:2 | bot_retail | 2000000.0 |
| bot:ret:3 | bot_retail | 2000000.0 |
| bot:ret:4 | bot_retail | 2000000.0 |
| bot:ret:5 | bot_retail | 2000000.0 |
| bot:ret:6 | bot_retail | 2000000.0 |
| bot:ret:7 | bot_retail | 2000000.0 |
| bot:ret:8 | bot_retail | 2000000.0 |
| bot:ret:9 | bot_retail | 2000000.0 |
| mm:1 | market_maker | 1000000000.0 |
| registry:default:bond | service | 0.0 |
| registry:default:operating | service | 0.0 |
| registry:review:bond | service | 0.0 |
| registry:review:operating | service | 0.0 |
| user:observer | user | 10000.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "0f0aaf86-222e-47a1-8b78-b679c4c6a098", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "0f0aaf86-222e-47a1-8b78-b679c4c6a098", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "58802f3a-9ce2-40eb-877e-5b908517e92a", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "58802f3a-9ce2-40eb-877e-5b908517e92a", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "ec755e7c-31a7-4a2e-aad6-9f7f31cfb694", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "ec755e7c-31a7-4a2e-aad6-9f7f31cfb694", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "5c5cee4d-c902-4b79-bd0c-4e367be2564c", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "5c5cee4d-c902-4b79-bd0c-4e367be2564c", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |

## 数据表计数

```json
{
  "accounts": 19,
  "attestation_adapter_calls": 0,
  "attestation_bond_reservations": 0,
  "attestation_cases": 0,
  "attestation_challenges": 0,
  "attestation_claims": 0,
  "attestation_decisions": 0,
  "attestation_materials": 0,
  "attestation_payments": 0,
  "attestation_quotes": 0,
  "attestation_reviews": 0,
  "attestation_services": 2,
  "auth_claims": 1,
  "chat_intro_fee_quotes": 0,
  "chat_messages": 0,
  "chat_threads": 0,
  "company_disclosures": 0,
  "company_facts": 0,
  "company_history": 7,
  "contract_agent_context": 0,
  "contracts": 0,
  "events": 10,
  "game_meta": 0,
  "ledger_entries": 0,
  "market_trades": 7,
  "news": 8,
  "news_chains": 0,
  "news_deliveries": 0,
  "news_evidence_case_submissions": 0,
  "news_evidence_contract_bindings": 0,
  "news_evidence_declarations": 0,
  "news_evidence_disclosures": 0,
  "news_evidence_items": 0,
  "news_evidence_packs": 0,
  "news_follows": 0,
  "news_market_shelves": 0,
  "news_ownership": 0,
  "news_scenario_meta": 0,
  "news_users": 16,
  "orders": 0,
  "positions": 58,
  "proposals": 0,
  "request_idempotency": 0,
  "right_events": 0,
  "rights": 0,
  "secure_app_configs": 0,
  "securities": 7,
  "user_hosting_context": 0,
  "user_hosting_state": 13,
  "user_preferences": 0,
  "wealth_public_cache": 0,
  "world_fact_publications": 0,
  "world_fact_records": 0,
  "world_plot_candidates": 0
}
```
