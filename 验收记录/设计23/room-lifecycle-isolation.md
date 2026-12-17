# 正式房间验收记录：room-lifecycle-isolation

- 房间：`iso-a-80ab32f8fd`（隔离临时目录）
- 生成时间：2026-12-17T13:21:05.232489+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | player | user:jia | 两房用相同玩家号、相同 request_key 分别委托默认机构（NO_OBJECTION） | POST /information/attestation/requests + /accept | case_a=508b2ceb-efd6-479b-896f-cfdbdece1027 case_b=63b847d6-9d75-4f0b-8c7b-281ded111ce6（互不相同） |  |
| 2 | 2026-12-17T09:01:00+00:00 | service | system | 仅推进 A 房逻辑时钟到 +60s（B 房仍 09:00） | 受控房间锚点 + 生产合约调度 | A 付款 1,000 且 SETTLED；B 现金/合约/事件不变 |  |
| 3 | 2026-12-17T11:05:00+00:00 | service | system | 仅推进 A 房到挑战截止 11:05 | 生产认证 tick（随合约调度周期） | A 签发 DEFAULT_PASS；B 无声明且案件仍 OPEN |  |
| 4 | 2026-12-17T11:05:00+00:00 | service | system | 推进 B 房到 +60s 与 11:05 | 生产调度 | B 付款一次并签发自己的 DEFAULT_PASS；A 声明数仍为 1 |  |

## 隔离核对

```json
{
  "same_players": [
    "user:b",
    "user:jia",
    "user:yi"
  ],
  "same_business_key": "same-business-key-001",
  "same_contract_title": "同一业务编号的付款合约",
  "case_a": "508b2ceb-efd6-479b-896f-cfdbdece1027",
  "case_b": "63b847d6-9d75-4f0b-8c7b-281ded111ce6",
  "contract_a": "b5397698-f49f-43b9-863d-00c40ffe44b1",
  "contract_b": "b7a810e1-fda7-4558-9c3c-03c6c2028b42",
  "claims_a": [
    {
      "claim_id": "5f28730f-3631-46b9-b62d-4b4415bb8f65",
      "case_id": "508b2ceb-efd6-479b-896f-cfdbdece1027",
      "conclusion": "DEFAULT_PASS",
      "version": 1,
      "statement_kind": "NO_OBJECTION_PASS",
      "root_claim_id": "5f28730f-3631-46b9-b62d-4b4415bb8f65"
    }
  ],
  "claims_b": [
    {
      "claim_id": "16428532-23ea-4542-94f4-cd385d7bbc3f",
      "case_id": "63b847d6-9d75-4f0b-8c7b-281ded111ce6",
      "conclusion": "DEFAULT_PASS",
      "version": 1,
      "statement_kind": "NO_OBJECTION_PASS",
      "root_claim_id": "16428532-23ea-4542-94f4-cd385d7bbc3f"
    }
  ]
}
```

## 账本与账户（真实 SQLite）

| 账户 | 类型 | 现金 |
|---|---|---|
| attestation:case:508b2ceb-efd6-479b-896f-cfdbdece1027:escrow | escrow | 0.0 |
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
| user:b | user | 500000.0 |
| user:jia | user | 1999000.0 |
| user:yi | user | 6001000.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|
| 2026-12-17T13:21:01.863990+00:00 | user:jia | CASH | -1000.0 | 605e2653-65a0-48b0-8f44-d44d871cc462 |
| 2026-12-17T13:21:01.863990+00:00 | user:yi | CASH | 1000.0 | 605e2653-65a0-48b0-8f44-d44d871cc462 |

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "a5ec8f17-66c6-46dd-8235-1ee71c82d5fa", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "a5ec8f17-66c6-46dd-8235-1ee71c82d5fa", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "68d5a667-4711-482c-9b04-70d86a24c938", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "68d5a667-4711-482c-9b04-70d86a24c938", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "81516f4d-6eb4-44ee-ab88-5af4f3af18b8", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "81516f4d-6eb4-44ee-ab88-5af4f3af18b8", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "7ba5e2f1-e84b-4fe1-a8f0-e509ed20b6ac", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "7ba5e2f1-e84b-4fe1-a8f0-e509ed20b6ac", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:jia", "mode": "NO_OBJECTION", "object_ref": "business:same-key-001", "quote_id": "85cf4ec9-c94a-40c6-8c99-7e2a49571dc0", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 0.0, "guarantee_limit": 0.0, "quote_id": "85cf4ec9-c94a-40c6-8c99-7e2a49571dc0", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "508b2ceb-efd6-479b-896f-cfdbdece1027", "challenge_deadline": "2026-12-17T11:05:00+00:00", "client_id": "user:jia", "close_at": "2026-12-17T11:05:00+00:00", "fee": 0.0, "fee_payer": "user:jia", "guarantee_... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | b5397698-f49f-43b9-863d-00c40ffe44b1 | {"contract_id": "b5397698-f49f-43b9-863d-00c40ffe44b1", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:jia", "user:yi"], "required_signers": ["user:jia", "user:yi"], "terms": {"rules": [{"act... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | b5397698-f49f-43b9-863d-00c40ffe44b1 | {"contract_id": "b5397698-f49f-43b9-863d-00c40ffe44b1", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:jia"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | b5397698-f49f-43b9-863d-00c40ffe44b1 | {"contract_id": "b5397698-f49f-43b9-863d-00c40ffe44b1", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:yi"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | b5397698-f49f-43b9-863d-00c40ffe44b1 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "b5397698-f49f-43b9-863d-00c40ffe44b1"} |
| 2026-12-17T09:01:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | b5397698-f49f-43b9-863d-00c40ffe44b1 | {"completes_contract": true, "condition_evidence": {"result": true}, "contract_id": "b5397698-f49f-43b9-863d-00c40ffe44b1", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:01:00Z", "reason": null, "... |
| 2026-12-17T11:05:00+00:00 | attestation.claim_issued |  | {"basis": {"basis": "no_valid_challenge_by_deadline", "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed", "challenge_deadline": "2026-12-17T11:05:00+00:00", "challenge_window_... |

## 数据表计数

```json
{
  "accounts": 22,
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
  "auth_claims": 3,
  "chat_intro_fee_quotes": 0,
  "chat_messages": 0,
  "chat_threads": 0,
  "company_disclosures": 0,
  "company_facts": 0,
  "company_history": 7,
  "contract_agent_context": 0,
  "contracts": 1,
  "events": 19,
  "game_meta": 0,
  "ledger_entries": 2,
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
  "news_users": 20,
  "orders": 70,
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
