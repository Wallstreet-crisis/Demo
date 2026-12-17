# 正式房间验收记录：room-lifecycle-open

- 房间：`life-496a1fac3d`（隔离临时目录）
- 生成时间：2026-12-17T13:20:54.208793+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | player | system | 通过 POST /rooms 开房（真实 RoomManager.start_room + 全部生产调度器） | POST /rooms | life-496a1fac3d |  |
| 2 | 2026-12-17T09:00:00+00:00 | player | user:observer | 读取默认核验官与独立复核席 | GET /information/attestation/services | 2 services; balances zero |  |
| 3 | 2026-12-17T09:00:00+00:00 | player | user:observer | 尝试用零余额默认机构担保 5,000（真实出资约束） | POST /information/attestation/requests (fake/default agency auto-offer) | HTTP 409 bond capacity; 0 quote, 0 case, 0 reservation, no minted cash |  |
| 4 | 2026-12-17T09:00:00+00:00 | service | system | 生产合约/认证调度完成一个真实经济周期 | ContractRuleScheduler._run_attestation_cycle -> AttestationService.tick(now=None) | ok, now=2026-12-17T09:00:00+00:00, adapter_calls=0 |  |
| 5 | 2026-12-17T09:00:00+00:00 | system | system | 重复 POST /rooms 与 /rooms/{id}/activate（已激活房间） | POST /rooms; POST /rooms/{id}/activate | same engine instance; services=2; no duplicate events/accounts |  |
| 6 | 2026-12-17T09:00:00+00:00 | system | system | 停房（真实 stop_room + 幂等 stop）、重开（真实 start_room）并再跑一个经济周期 | POST /rooms/{id}/close; RoomManager.stop_room; POST /rooms/{id}/activate | default world rows unchanged (2 services, 4 zero-balance accounts, 2 events) |  |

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
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "287f01a8-19ce-4f99-b513-174f8ebf1862", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "287f01a8-19ce-4f99-b513-174f8ebf1862", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "d0618dfd-be67-4772-93dc-cae71c1bdc1f", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "d0618dfd-be67-4772-93dc-cae71c1bdc1f", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "809bf450-9cbd-4f91-894c-cef66371a9b7", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "809bf450-9cbd-4f91-894c-cef66371a9b7", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "37f663d0-e6f5-4c79-88d6-7e2ec9052b36", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "37f663d0-e6f5-4c79-88d6-7e2ec9052b36", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "8bfbff9a-ab72-4c13-abc0-faaa2b8cf306", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["ORBIT_LOG"], "tags": ["system_spawn"], "truth_payload"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "8bfbff9a-ab72-4c13-abc0-faaa2b8cf306", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "内部邮件证实：ORBIT_LOG 的‘神谕’决策系统... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "8bfbff9a-ab72-4c13-abc0-faaa2b8cf306", "delivered_at": "2026-12-17T09:00:00Z", "delivery_id": "90eb1ca1-f913-4b7c-a4de-b48d8813b4c0", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "8bfbff9a-ab72-4c13-abc0-faaa2b8cf306", "delivered_at": "2026-12-17T09:00:00Z", "delivery_id": "d9c35fc9-f169-4127-944f-22021965cea4", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |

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
  "events": 14,
  "game_meta": 0,
  "ledger_entries": 0,
  "market_trades": 7,
  "news": 10,
  "news_chains": 0,
  "news_deliveries": 2,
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
  "orders": 28,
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
