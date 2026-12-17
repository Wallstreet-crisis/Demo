# 正式房间验收记录：room-lifecycle-stop-sentinel

- 房间：`stop-a-d5508934f0`（隔离临时目录）
- 生成时间：2026-12-17T13:21:15.008555+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | service | system | A 房激活 1 小时后到期的哨兵合约，等待生产调度在 09:00 实际扫描 | POST /contracts/* + 生产 ContractRuleScheduler（含认证 tick） | candidates>=1, failed=0, 未到期不付款、无 rule 事件 |  |
| 2 | 2026-12-17T10:00:00+00:00 | system | system | 停止 A 房并把其逻辑时钟（仅 meta 锚点）拨到 10:00 到期时刻 | POST /rooms/{id}/close -> RoomManager.stop_room | A inactive；不发送任何会触发自动重开的 HTTP 请求 |  |
| 3 | 2026-12-17T10:00:00+00:00 | service | system | A 停房期间在 B 房激活一次性付款合约 | POST /contracts/* + 生产调度 | B 在 1-2 个周期内付款 500；A 未受影响 |  |
| 4 | 2026-12-17T10:00:00+00:00 | observe | observe | 静默观察 2.6s（≥2 个 1s 调度周期）：哨兵到期但房间已停 | room_scenario_support.observe_quiet（仅负向检查） | 账本/事件/合约状态完全不变；无后台回调 |  |
| 5 | 2026-12-17T10:00:00+00:00 | service | system | 重开 A 房（时钟仍为 10:00） | POST /rooms/{id}/activate | 哨兵合约由生产调度自动执行一次并 SETTLED，B 房余额不变 |  |
| 6 | 2026-12-17T10:00:00+00:00 | system | system | 再等两个调度周期、重复停房/重开后检查重复执行 | RoomManager.stop_room; POST /rooms/{id}/activate | 哨兵 rule 事件仍为 1，余额不变（不重复付款） |  |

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
| user:jia | user | 99000.0 |
| user:yi | user | 11000.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|
| 2026-12-17T13:21:11.399180+00:00 | user:jia | CASH | -1000.0 | 5e71f962-8e95-4aab-8dab-0a198e802dd0 |
| 2026-12-17T13:21:11.399180+00:00 | user:yi | CASH | 1000.0 | 5e71f962-8e95-4aab-8dab-0a198e802dd0 |

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "093201c9-27d4-4be8-8946-2082c70b637d", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "093201c9-27d4-4be8-8946-2082c70b637d", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "789bd93d-6efd-4442-baa2-ac2d5e0a2a0d", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "789bd93d-6efd-4442-baa2-ac2d5e0a2a0d", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "dacc8f71-d561-4ac7-a979-80bb6be670bc", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "dacc8f71-d561-4ac7-a979-80bb6be670bc", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "e89cc4fd-e6f1-48c5-89e7-17cbf0f4209d", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "e89cc4fd-e6f1-48c5-89e7-17cbf0f4209d", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4 | {"contract_id": "b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:jia", "user:yi"], "required_signers": ["user:jia", "user:yi"], "terms": {"rules": [{"act... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4 | {"contract_id": "b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:jia"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4 | {"contract_id": "b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:yi"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4"} |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "0469a5c0-27f6-4922-b0f4-45010ee8456c", "created_at": "2026-12-17T10:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ANALYST_REPORT", "symbols": ["BIO_SYNTH"], "tags": ["system_spawn"], "trut... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "0469a5c0-27f6-4922-b0f4-45010ee8456c", "created_at": "2026-12-17T10:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "【深网分析】维持 BIO_SYNTH ‘强力买入’评... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "0469a5c0-27f6-4922-b0f4-45010ee8456c", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "277c44bd-e21e-40bf-972b-cac3cc9eac54", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "0469a5c0-27f6-4922-b0f4-45010ee8456c", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "976ff72b-8afe-441c-84af-cd224f025d3a", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T10:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4 | {"completes_contract": true, "condition_evidence": {"result": true}, "contract_id": "b4ab7d0e-0927-451c-b99b-f4e1c53e3cf4", "evaluated": true, "executed": true, "executed_at": "2026-12-17T10:00:00Z", "reason": null, "... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "created_at": "2026-12-17T10:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "RUMOR", "symbols": ["ORBIT_LOG"], "tags": ["system_spawn"], "truth_payload... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "created_at": "2026-12-17T10:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "暗网监控：ORBIT_LOG 的加密通讯协议已被暴力... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "12787b29-0ebb-4fba-a3e8-eaf1a350513c", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "ed446628-fd10-42a5-b074-e4122bf93dae", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "e331ceb5-c441-468b-acb4-4a236e3dfe10", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "bfb6153a-8bd2-40df-95e3-9484773c9fcf", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |
| 2026-12-17T10:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "4de761b7-052f-4833-8ba2-42a7fb1960ff", "delivered_at": "2026-12-17T10:00:00Z", "delivery_id": "0248fb89-192b-4680-bb36-702cb4bfbeb3", "delivery_reason": "SYSTEM_SPAWN", "from_actor_id": "system", "to_play... |

## 数据表计数

```json
{
  "accounts": 20,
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
  "auth_claims": 2,
  "chat_intro_fee_quotes": 0,
  "chat_messages": 0,
  "chat_threads": 0,
  "company_disclosures": 0,
  "company_facts": 0,
  "company_history": 7,
  "contract_agent_context": 0,
  "contracts": 1,
  "events": 26,
  "game_meta": 0,
  "ledger_entries": 2,
  "market_trades": 7,
  "news": 12,
  "news_chains": 0,
  "news_deliveries": 7,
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
  "news_users": 18,
  "orders": 70,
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
