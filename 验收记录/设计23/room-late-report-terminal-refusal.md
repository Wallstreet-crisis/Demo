# 正式房间验收记录：room-late-report-terminal-refusal

- 房间：`late-refuse-2897460a30`（隔离临时目录）
- 生成时间：2026-12-17T13:22:54.009450+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | player | system | 开房并 bootstrap 全员（JIA/YI/B/旁观者/线人/赞助者）；赞助者真实转账 20,000 到默认机构保证金 | POST /rooms; POST /players/bootstrap; POST /contracts/* | 真实房间启动；默认机构零余额起步 |  |
| 2 | 2026-12-17T09:00:00+00:00 | player | user:jia | 委托默认机构 NO_OBJECTION 监控（观察 D0-D30，挑战截止 D60，无 late_evidence opt-in） | POST /information/attestation/requests + /accept | case=c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e; fee=10000.0 托管; guarantee=20000.0 预占; late_evidence.allow=False |  |
| 3 | 2027-02-15T09:00:00+00:00 | service | system | D30 空闲、D60 截止：生产认证周期在无有效挑战时签发 DEFAULT_PASS | 生产 ContractRuleScheduler 认证 tick（now=None） | claim=cebeaa44-9be0-433e-8bd3-8b806f7859b6, DEFAULT_PASS v1, investigated=False, adapter_calls=0 |  |
| 4 | 2027-02-16T09:00:00+00:00 | player | user:b | 建立与允许迟到分支相同的证据：私人情报、真实培训付款、公开公告、私信、声明、证据包（含 REVIEWER_ONLY 与底稿） | NewsService 输入种子 + POST /chat/pm/* + /information/evidence/declarations\|reference\|packs | pack=6b77952e-d544-5322-a28f-9d4963390bc9; 11 items；底稿 withheld |  |
| 5 | 2027-02-16T09:00:00+00:00 | player | user:b | D61（普通挑战截止后）用同一证据包对 DEFAULT_PASS 提出迟到挑战 | POST /information/attestation/cases/{id}/challenges {pack_id,...} | status=LATE final；deposit_paid=False；adapter_calls=0；bond/ledger/D_OPERATING 不变 |  |
| 6 | 2027-02-16T09:00:00+00:00 | player | user:b | 同 request_key 重放迟到挑战 | POST /information/attestation/cases/{id}/challenges（应用幂等层） | 返回首次响应同一 challenge_id；无第二次存款/挑战记录 |  |
| 7 | 2027-07-16T09:00:00+00:00 | service | system | D211 责任期结束：案件关闭并释放 20,000 保证金额度 | 生产认证 tick（关闭/释放） | status=CLOSED; reservation=RELEASED(consumed=0, released=20000); bond 仍 20,000 |  |
| 8 | 2027-07-16T09:00:00+00:00 | observe | user:b | 核对信用/担保公开范围 | GET /information/credit/{subject}; /information/credit/{service}/guarantees | self: DEFAULT_PASS×1, overturned=0；public: 0 records，无 case_id/保证金泄露 |  |

## 旧场景参数（终局拒绝分支）

```json
{
  "JIA_initial": 2000000.0,
  "YI_initial": 6000000.0,
  "B_initial": 500000.0,
  "retainer": 1000000.0,
  "case_fee": 10000.0,
  "bond_funded": 20000.0,
  "guarantee_limit": 20000.0,
  "training_fee": 50000.0,
  "challenge_deposit_override": 10000.0,
  "result": "LATE final, deposit not paid, no review/adapter, bond unconsumed"
}
```

## 账本与账户（真实 SQLite）

| 账户 | 类型 | 现金 |
|---|---|---|
| attestation:case:c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e:escrow | escrow | 0.0 |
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
| registry:default:bond | service | 20000.0 |
| registry:default:operating | service | 10000.0 |
| registry:review:bond | service | 0.0 |
| registry:review:operating | service | 0.0 |
| user:b | user | 549000.0 |
| user:informant | user | 100000.0 |
| user:informant2 | user | 100000.0 |
| user:informant3 | user | 100000.0 |
| user:jia | user | 990000.0 |
| user:mallory | user | 100000.0 |
| user:reporter | user | 100000.0 |
| user:sponsor | user | 0.0 |
| user:yi | user | 6951000.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|
| 2026-12-17T13:22:50.283746+00:00 | user:sponsor | CASH | -20000.0 | 3d8be875-18fa-4d1e-899a-5b37215ba2d6 |
| 2026-12-17T13:22:50.283746+00:00 | registry:default:bond | CASH | 20000.0 | 3d8be875-18fa-4d1e-899a-5b37215ba2d6 |
| 2026-12-17T13:22:50.331650+00:00 | user:jia | CASH | -1000000.0 | f5502861-67d5-4b11-9f8f-80dd820d3dd8 |
| 2026-12-17T13:22:50.331650+00:00 | user:yi | CASH | 1000000.0 | f5502861-67d5-4b11-9f8f-80dd820d3dd8 |
| 2026-12-17T13:22:50.370396+00:00 | user:jia | CASH | -10000.0 | attestation-pay:025a01a6-c972-59ad-9330-b6774f4ae29c |
| 2026-12-17T13:22:50.370396+00:00 | attestation:case:c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e:escrow | CASH | 10000.0 | attestation-pay:025a01a6-c972-59ad-9330-b6774f4ae29c |
| 2026-12-17T13:22:52.122790+00:00 | attestation:case:c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e:escrow | CASH | -10000.0 | attestation-pay:fdd88988-6368-54ec-aa7c-4f4e9927c50b |
| 2026-12-17T13:22:52.122790+00:00 | registry:default:operating | CASH | 10000.0 | attestation-pay:fdd88988-6368-54ec-aa7c-4f4e9927c50b |
| 2026-12-17T13:22:52.670811+00:00 | user:b | CASH | -1000.0 | 240f1967-5c83-4726-b07d-0b684f935136 |
| 2026-12-17T13:22:52.670811+00:00 | user:yi | CASH | 1000.0 | 240f1967-5c83-4726-b07d-0b684f935136 |
| 2026-12-17T13:22:52.812135+00:00 | user:yi | CASH | -50000.0 | 05de3265-3b44-4e96-bacb-2a0105934cb8 |
| 2026-12-17T13:22:52.812135+00:00 | user:b | CASH | 50000.0 | 05de3265-3b44-4e96-bacb-2a0105934cb8 |

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "790e44aa-f7b9-4d11-92f3-4f536d443930", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "790e44aa-f7b9-4d11-92f3-4f536d443930", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "af54e16c-37e5-4516-a130-b9719c828948", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "af54e16c-37e5-4516-a130-b9719c828948", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "6b8eec1a-6471-4524-858d-d4d99628e0d4", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "6b8eec1a-6471-4524-858d-d4d99628e0d4", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "9f688313-2f17-4926-95a9-086c9acd09fd", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "9f688313-2f17-4926-95a9-086c9acd09fd", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9 | {"contract_id": "dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9", "created_at": "2026-12-17T09:00:00Z", "kind": "SERVICE", "parties": ["user:sponsor", "registry:default:bond"], "required_signers": ["user:sponsor"], "terms": {"n... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9 | {"contract_id": "dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:sponsor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SETTLED | dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9 | {"completes_contract": true, "contract_id": "dc1b263c-e90d-4dbb-8a6e-07cc3cddb4e9", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:00:00Z", "settlement_event_id": "3d8be875-18fa-4d1e-899a-5b3721... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 6c700669-bf8a-492f-a35a-9c1cb0979b96 | {"contract_id": "6c700669-bf8a-492f-a35a-9c1cb0979b96", "created_at": "2026-12-17T09:00:00Z", "kind": "SERVICE", "parties": ["user:jia", "user:yi"], "required_signers": ["user:jia", "user:yi"], "terms": {"transfers": ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 6c700669-bf8a-492f-a35a-9c1cb0979b96 | {"contract_id": "6c700669-bf8a-492f-a35a-9c1cb0979b96", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:jia"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 6c700669-bf8a-492f-a35a-9c1cb0979b96 | {"contract_id": "6c700669-bf8a-492f-a35a-9c1cb0979b96", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:yi"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 6c700669-bf8a-492f-a35a-9c1cb0979b96 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "6c700669-bf8a-492f-a35a-9c1cb0979b96"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SETTLED | 6c700669-bf8a-492f-a35a-9c1cb0979b96 | {"completes_contract": true, "contract_id": "6c700669-bf8a-492f-a35a-9c1cb0979b96", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:00:00Z", "settlement_event_id": "f5502861-67d5-4b11-9f8f-80dd82... |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:jia", "mode": "NO_OBJECTION", "object_ref": "business:non-compete-180d", "quote_id": "6e569991-9e76-4796-b8ef-27a8d9b6ff05", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 10000.0, "guarantee_limit": 20000.0, "quote_id": "6e569991-9e76-4796-b8ef-27a8d9b6ff05", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 10000.0, "case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "challenge_id": null, "from_account": "user:jia", "kind": "FEE_ESCROW", "payment_key": "case:c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e:fee_escrow", "to... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "challenge_deadline": "2027-02-15T09:00:00+00:00", "client_id": "user:jia", "close_at": "2027-07-15T09:00:00+00:00", "fee": 10000.0, "fee_payer": "user:jia", "guaran... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 20000.0, "bond_account": "registry:default:bond", "case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "service_id": "registry:default"} |
| 2027-02-15T09:00:00+00:00 | attestation.payment |  | {"amount": 10000.0, "case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "challenge_id": null, "from_account": "attestation:case:c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e:escrow", "kind": "FEE_RELEASE", "payment_key": "case:... |
| 2027-02-15T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"basis": "no_valid_challenge_by_deadline", "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed", "challenge_deadline": "2027-02-15T09:00:00+00:00", "challenge_window_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "0bef6972-6158-40a8-a10d-4e04bb549423", "created_at": "2027-01-26T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": {"insi... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant", "card_id": "0bef6972-6158-40a8-a10d-4e04bb549423", "created_at": "2027-01-26T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "培训报名表：乙公司三名员工报名“竞争... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:reporter", "card_id": "0bef6972-6158-40a8-a10d-4e04bb549423", "created_at": "2027-01-26T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": "47ebef39-6a40-4c70-a7a1-9e83c7a8eacd", "risk_roll": ... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "d01fb2be-e607-48bb-a274-6a5f8d8f96dc", "created_at": "2027-01-26T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": {"insi... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant2", "card_id": "d01fb2be-e607-48bb-a274-6a5f8d8f96dc", "created_at": "2027-01-26T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "付款回单线索：咨询公司向培训讲师支... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "158d9cf3-88e0-4c4f-8218-c8fe48036319", "created_at": "2027-01-26T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": {"insi... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant3", "card_id": "158d9cf3-88e0-4c4f-8218-c8fe48036319", "created_at": "2027-01-26T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "匿名线人提供：培训项目内部排班表与... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "0bef6972-6158-40a8-a10d-4e04bb549423", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "3a178fe4-2619-4fca-b86a-959bbd320a7b", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:informant",... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "0bef6972-6158-40a8-a10d-4e04bb549423", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "affd88f5-420b-4a0e-95d2-c30c5f9f292f", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:reporter", ... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d01fb2be-e607-48bb-a274-6a5f8d8f96dc", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "6147782e-dd4c-4bea-b92f-27d4c9041086", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:informant2"... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "158d9cf3-88e0-4c4f-8218-c8fe48036319", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "81a79c85-4c80-418f-b405-16a28a237734", "delivery_reason": "PURCHASED", "from_actor_id": "user:informant3", "t... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_OWNERSHIP_GRANTED |  | {"card_id": "158d9cf3-88e0-4c4f-8218-c8fe48036319", "granted_at": "2027-01-26T09:00:00Z", "granter_id": "user:informant3", "to_user_id": "user:b"} |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "created_at": "2027-01-26T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "DISCLOSURE", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": ... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "created_at": "2027-01-26T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "正式公告：本季度合规培训采购完成。", "varia... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "9d36289c-e47a-4b05-b13e-c456ddabd30d", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "49f202f3-e1f8-41e5-aac0-5a7d6ef62b99", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "030582ec-1854-4be3-b7f6-1a9186ae4425", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "9faa5b54-adc9-4031-8930-15da5bf30d86", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "d1febbb4-b69e-441e-94d6-6d5761345ac6", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "65b67509-dace-455a-91b8-2aa6d65a2bde", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "4dcd6b05-14ce-456a-a50c-b6d04ba88a9c", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "d4c9e192-d4a4-4702-aa2f-466e954cbaca", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "fbfc39a8-b255-4ec0-8c6f-46ace6383fdb", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "7356239b-e145-4ca5-876b-7120980236be", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "8ec888af-4491-4d99-b0d0-41721a2f3bb6", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "790e28ed-7d5f-4941-8471-17ec03c4657e", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "6f543cf7-6d7f-4bcd-84f2-e1194f8423c9", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "0adc8749-a665-49c0-a173-1da3cc92415e", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "21c3b27a-e2fb-4b0f-ad53-ef9d0eede6bc", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "7c6db657-65b0-4109-b7bd-46aa3b43980b", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "3cd1a83b-ac92-4389-a1df-a836c24ad7d3", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "2acd147a-a84c-44e6-b470-a1ecbbedb321", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "6a75a3a3-cc81-47a6-a902-46217a0aba18", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "ebd793b1-9fe4-40e4-ab77-8a3b882194f3", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "96e9650f-90a4-478b-a19d-6a9c04b58134", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "7fcafd56-b84a-4ec1-b886-1bbe584fe006", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "98c685a6-f12a-4d09-8658-257f0c615afa", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "e0dee8e7-a8d1-4146-a38c-05bcc911783f", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "c02c87d4-80da-46d8-aed9-5351e22b374d", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "f39e00fc-3d11-4e66-8a69-35e637cab00f", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "e822e902-d5fc-48b6-80da-92dbdf4f2d9f", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "db6f5990-41fc-4446-b1b2-02535a331ff6", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "e7b93aaa-cf85-4dc3-a3b0-f4f6b24016d1", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "41a7fa59-8885-4718-a6ef-c2eb79e37817", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "467d686a-e93c-46c8-8b5c-640a3f9fd7d9", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "delivered_at": "2027-01-26T09:00:00Z", "delivery_id": "8dbfb89a-f607-4bbb-afea-3bd28a21da98", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-01-26T09:00:00+00:00 | EventType.NEWS_BROADCASTED |  | {"broadcast_id": "c4e45d4f-6bdd-4395-a967-19bc18342bf9", "broadcasted_at": "2027-01-26T09:00:00Z", "card_id": "d49e9a04-aa86-493b-bb75-d19939a7d176", "channel": "GLOBAL_MANDATORY", "delivered_count": 32, "variant_id":... |
| 2026-12-17T13:22:52.675816+00:00 | EventType.CHAT_INTRO_FEE_PAID |  | {"fee_cash": 1000.0, "paid_at": "2026-12-17T13:22:52.673835Z", "poor_user_id": "user:b", "rich_user_id": "user:yi", "thread_id": "pm:user:b\|user:yi"} |
| 2026-12-17T13:22:52.684114+00:00 | EventType.CHAT_THREAD_OPENED |  | {"opened_at": "2026-12-17T13:22:52.684114Z", "participant_a": "user:b", "participant_b": "user:yi", "thread_id": "pm:user:b\|user:yi"} |
| 2026-12-17T13:22:52.706154+00:00 | EventType.CHAT_MESSAGE_SENT |  | {"content": "那批培训只是普通客户支持，我们从未向竞争者提供技术支持。", "message_id": "1adfcd94-393d-4833-8d2f-091fb20f8111", "message_type": "TEXT", "payload": {"anonymous": false, "mentions_contracts": [], "mentions_players": [], "sender_caste... |
| 2026-12-17T13:22:52.719575+00:00 | EventType.CHAT_THREAD_OPENED |  | {"opened_at": "2026-12-17T13:22:52.719575Z", "participant_a": "user:b", "participant_b": "user:informant", "thread_id": "pm:user:b\|user:informant"} |
| 2026-12-17T13:22:52.740917+00:00 | EventType.CHAT_MESSAGE_SENT |  | {"content": "我是培训项目内部人员，报名表和讲师安排均由我经手。", "message_id": "04f33722-2b33-4e66-a9c7-2a1bff7e6abb", "message_type": "TEXT", "payload": {"anonymous": false, "mentions_contracts": [], "mentions_players": [], "sender_caste": ... |
| 2027-02-05T09:00:00+00:00 | EventType.CONTRACT_CREATED | 692c04b9-8488-4da0-ac9b-99f03c5918fc | {"contract_id": "692c04b9-8488-4da0-ac9b-99f03c5918fc", "created_at": "2027-02-05T09:00:00Z", "kind": "SERVICE", "parties": ["user:yi", "user:b"], "required_signers": ["user:yi", "user:b"], "terms": {"transfers": [{"a... |
| 2027-02-05T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 692c04b9-8488-4da0-ac9b-99f03c5918fc | {"contract_id": "692c04b9-8488-4da0-ac9b-99f03c5918fc", "signed_at": "2027-02-05T09:00:00Z", "signer": "user:yi"} |
| 2027-02-05T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 692c04b9-8488-4da0-ac9b-99f03c5918fc | {"contract_id": "692c04b9-8488-4da0-ac9b-99f03c5918fc", "signed_at": "2027-02-05T09:00:00Z", "signer": "user:b"} |
| 2027-02-05T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 692c04b9-8488-4da0-ac9b-99f03c5918fc | {"activated_at": "2027-02-05T09:00:00Z", "contract_id": "692c04b9-8488-4da0-ac9b-99f03c5918fc"} |
| 2027-02-05T09:00:00+00:00 | EventType.CONTRACT_SETTLED | 692c04b9-8488-4da0-ac9b-99f03c5918fc | {"completes_contract": true, "contract_id": "692c04b9-8488-4da0-ac9b-99f03c5918fc", "runs_after": null, "runs_before": null, "settled_at": "2027-02-05T09:00:00Z", "settlement_event_id": "05de3265-3b44-4e96-bacb-2a0105... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "a76b5f97e1ad3afd3d56dfa3a982923e47b81f556e7fa4f2f80a839c845cd5c0", "material_id": "f00a5130-57ce-48fd-bc7d-377eb761e004", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "6cde02908cf4257ad6599e047a3a76817155bbaa5a9526933a881028b74301a1", "material_id": "bc2a8e93-1f63-4416-8f37-99d20a737727", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "6ce0d740448b7bd17f23399e7ae8e2dd775548bdab5b805197d9a16814b6ee1a", "material_id": "9a24f953-734a-4b5f-b3f1-1d54d32fdbc0", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "1904c0f65dcd9438c2dcf2cf81196265032e8d16ed23dc93691321f0b05c998f", "material_id": "7ef54c5f-321c-4df8-ac9f-56a684a11168", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "9967ed08228f28f697903fd8cf246b24743bc158e90d922662d8baea88b827d6", "material_id": "c3a96982-9fe5-4215-a8d0-5a876fb64453", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "9b99a6604781a3d9be36d509541d1d3d842920d6619a3cf1c4c220ac1a4234fa", "material_id": "23bbf227-6380-4fa5-bbeb-e39be1ba4cdb", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "12351b0aa4d60164daeaa92cb54b6d425561eb88d27fffc9b2cf734d9e963870", "material_id": "9bc676bc-8c72-4a9e-b2a1-878a23b5c5d6", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "45bf339d5067c974a2ee65dd2650a0c8a4c762056f6bfef11305ea74118de915", "material_id": "f42bceab-f6f8-428e-9cbf-89804b1ae5e1", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "b9858f9afc111a94ca94d87710822265e3fa3852f5331f5cff7539a39121089f", "material_id": "5db5c83e-1a87-4e91-9a3f-0e59f3c309eb", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "e8d5ee976b395396967f5a5b2464c5cb2c22fbefc5d3507dc2f5a4040d4b27ea", "material_id": "c7997272-a0bc-448c-beff-78b9896e5553", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "de16a08d6f7fe7b90cf654b1366eefca367a7c35f5c1c90fc31a762d5287884d", "material_id": "165ef6ec-a9e7-4607-80e3-b0d3ab29e438", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "digest": "c5232a6a95eabe5c6521b0027267b801a84747e3dd131bca84063dd456d26758", "material_id": "ad5af792-b066-4012-9b03-bc3cbc696ecb", "replaces_material_id": null, "s... |
| 2027-02-16T09:00:00+00:00 | attestation.challenge_submitted |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "challenge_id": "be2ef2f5-b848-4486-8e23-b5ef47a5d736", "claim_id": "cebeaa44-9be0-433e-8bd3-8b806f7859b6", "late": true, "no_review": false} |
| 2027-02-16T09:00:00+00:00 | attestation.challenge_ruled |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "challenge_id": "be2ef2f5-b848-4486-8e23-b5ef47a5d736", "deposit_paid": false, "final": true, "reason": "challenge filed after the challengeable deadline", "ruling":... |
| 2027-07-16T09:00:00+00:00 | attestation.case_closed |  | {"case_id": "c2d5d031-e9e7-41f4-ae99-3ab87f0eae7e", "reason": "responsibility period ended; case closed"} |

## 数据表计数

```json
{
  "accounts": 28,
  "attestation_adapter_calls": 0,
  "attestation_bond_reservations": 1,
  "attestation_cases": 1,
  "attestation_challenges": 1,
  "attestation_claims": 1,
  "attestation_decisions": 0,
  "attestation_materials": 12,
  "attestation_payments": 2,
  "attestation_quotes": 1,
  "attestation_reviews": 0,
  "attestation_services": 2,
  "auth_claims": 9,
  "chat_intro_fee_quotes": 0,
  "chat_messages": 2,
  "chat_threads": 2,
  "company_disclosures": 0,
  "company_facts": 0,
  "company_history": 7,
  "contract_agent_context": 0,
  "contracts": 3,
  "events": 98,
  "game_meta": 0,
  "ledger_entries": 12,
  "market_trades": 7,
  "news": 17,
  "news_chains": 0,
  "news_deliveries": 36,
  "news_evidence_case_submissions": 1,
  "news_evidence_contract_bindings": 0,
  "news_evidence_declarations": 2,
  "news_evidence_disclosures": 0,
  "news_evidence_items": 11,
  "news_evidence_packs": 1,
  "news_follows": 1,
  "news_market_shelves": 0,
  "news_ownership": 1,
  "news_scenario_meta": 0,
  "news_users": 32,
  "orders": 42,
  "positions": 58,
  "proposals": 0,
  "request_idempotency": 6,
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
