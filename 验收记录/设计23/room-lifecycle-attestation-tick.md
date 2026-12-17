# 正式房间验收记录：room-lifecycle-attestation-tick

- 房间：`attest-dd5d8a0494`（隔离临时目录）
- 生成时间：2026-12-17T13:21:21.191884+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | player | user:client | 向默认核验官委托 NO_OBJECTION 核验（观察 10:00-11:00，挑战窗 300s） | POST /information/attestation/requests（默认 NPC 自动 OFFER）+ /accept | case_id=82254f90-e5e5-48a3-8a5b-324bce9b6234 |  |
| 2 | 2026-12-17T11:00:00+00:00 | service | system | 逻辑 11:00（挑战截止 11:05 之前）等待生产认证周期 | 生产 AttestationService.tick(now=None)（无手工调用） | status=OPEN, claims=0, adapter_calls=0 |  |
| 3 | 2026-12-17T11:05:00+00:00 | service | system | 逻辑 11:05 生产认证周期自动签发默认通过声明 | 生产调度的认证 tick；随后 GET /information/attestation/cases\|claims | DEFAULT_PASS v1, status=ISSUED, adapter_calls=0；旁观者 404 通用拒绝 |  |
| 4 | 2026-12-17T11:05:00+00:00 | service | system | 同一时刻再经过至少一个生产认证周期 | 生产调度（重复 tick 幂等） | claims=1, adapter_calls=0, cases=1 |  |

## 账本与账户（真实 SQLite）

| 账户 | 类型 | 现金 |
|---|---|---|
| attestation:case:82254f90-e5e5-48a3-8a5b-324bce9b6234:escrow | escrow | 0.0 |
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
| user:client | user | 100000.0 |
| user:mallory | user | 100000.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "bd66dd90-5998-459c-be8c-6c577c10cb92", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "bd66dd90-5998-459c-be8c-6c577c10cb92", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "fc67176f-b58b-4bc2-a2ce-5e992fd80085", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "fc67176f-b58b-4bc2-a2ce-5e992fd80085", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "7363e19a-2132-466f-abbe-c217737b2794", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "7363e19a-2132-466f-abbe-c217737b2794", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "981bd459-5001-4d85-ad95-95773a9e7eb2", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "981bd459-5001-4d85-ad95-95773a9e7eb2", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:client", "mode": "NO_OBJECTION", "object_ref": "contract:no-objection-1", "quote_id": "917aeb94-5a88-40c9-bc64-1a434621847b", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 0.0, "guarantee_limit": 0.0, "quote_id": "917aeb94-5a88-40c9-bc64-1a434621847b", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "82254f90-e5e5-48a3-8a5b-324bce9b6234", "challenge_deadline": "2026-12-17T11:05:00+00:00", "client_id": "user:client", "close_at": "2026-12-17T11:05:00+00:00", "fee": 0.0, "fee_payer": "user:client", "guar... |
| 2026-12-17T11:05:00+00:00 | attestation.claim_issued |  | {"basis": {"basis": "no_valid_challenge_by_deadline", "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed", "challenge_deadline": "2026-12-17T11:05:00+00:00", "challenge_window_... |

## 数据表计数

```json
{
  "accounts": 21,
  "attestation_adapter_calls": 0,
  "attestation_bond_reservations": 0,
  "attestation_cases": 1,
  "attestation_challenges": 0,
  "attestation_claims": 1,
  "attestation_decisions": 0,
  "attestation_materials": 0,
  "attestation_payments": 0,
  "attestation_quotes": 1,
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
  "contracts": 0,
  "events": 14,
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
  "news_users": 18,
  "orders": 42,
  "positions": 58,
  "proposals": 0,
  "request_idempotency": 2,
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
