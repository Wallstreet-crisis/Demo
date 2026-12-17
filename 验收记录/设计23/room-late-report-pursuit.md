# 正式房间验收记录：room-late-report-pursuit

- 房间：`late-pursue-bc333cb377`（隔离临时目录）
- 生成时间：2026-12-17T13:23:10.973165+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | player | system | 开房、bootstrap 全员；赞助者经真实结算合约向默认机构保证金转入 2,000,000 | POST /rooms; /players/bootstrap; /contracts/* | bond=registry:default:bond 2,000,000；默认机构其余账户仍为零 |  |
| 2 | 2026-12-17T09:00:00+00:00 | player | user:jia | 支付 1,000,000 不竞争报酬后，委托 180 天 PERIODIC 核验（30 天报告、30 天挑战窗、150 天责任期、挑战押金 100,000、late_evidence=LATE_EVIDENCE） | POST /contracts/*; POST /information/attestation/requests + /accept; POST cases/{id}/materials | case=17f70d36-110a-461b-ac55-a66ddd84b93d; neutral intake=3580ae0f-c6d8-468c-8acd-e084d1b49930; fee escrow 50,000; guarantee reserved 200,000 |  |
| 3 | 2027-06-15T09:00:00+00:00 | service | system | D30..D180：生产调度逐期签发 6 份 NOT_FOUND 报告；D60 后 3 份绑定 p1 的合约生效并被调度求值 | 生产认证 tick + ContractRuleScheduler 合约批（now=None） | 6×NOT_FOUND（adapter_calls=6）；fixed/follow/reward 均 NOT_ACCEPTED、未付款；C 运营账户 50,000 |  |
| 4 | 2027-07-05T09:00:00+00:00 | player | user:b | D120-D200：收集私人情报/公开公告/真实培训收据/私信/声明，构建 11 项证据包（REVIEWER_ONLY 1 项、底稿 withheld） | NewsService 输入种子 + 真实 HTTP /chat/pm/* + /information/evidence/* | pack=2c93767c-b3f5-5e43-89d5-7e10998ad8e9; 11 items；B 余额 549000.0 |  |
| 5 | 2027-07-05T09:00:00+00:00 | player | user:b | D200：以证据包对 p1 报告提起迟到挑战（押金 100,000 真实托管） | POST /information/attestation/cases/{id}/challenges {pack_id, claim_id, adapter_signals} | challenge=fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2 OPEN; late_evidence=True; track=LATE_EVIDENCE; deposit=100,000; adapter_calls 仍 6 |  |
| 6 | 2027-07-05T09:00:00+00:00 | observe | observe | 核对证据材料权限：B 可见 REVIEWER_ONLY 底稿；JIA/YI 不可见线人身份与工作底稿；旁观者 404 | GET /information/attestation/cases/{id}/materials; GET /information/evidence/packs/{id} | materials: B=14, JIA=12, YI=12; no private leak |  |
| 7 | 2027-07-05T09:00:00+00:00 | system | system | 挑战受理后立即重启服务（真实停房 + 重建 client + 重开） | env.restart_server(): POST /rooms/{id}/close -> POST /rooms/{id}/activate | restart 前 challenge.status=OPEN；时钟/押金/声明/材料持久化 |  |
| 8 | 2027-07-05T09:00:00+00:00 | service | system | 重启后生产调度复核迟到挑战：更正 p1，保留原版（SUPERSEDED），新版本 v2 CORRECTION/FOUND | 生产认证 tick 自动 review（非手工 review_challenge） | challenge=fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2 OVERTURNED final；old p1 SUPERSEDED→c0af2d45-0a1a-4240-a073-d763d9ee8158；adapter_calls=7 |  |
| 9 | 2027-07-05T09:00:00+00:00 | service | system | 核对挑战结算：押金退回、保证金支付 120,000/客户分成 60,000/复核费 20,000；预占 200,000 消费 | 生产 tick 结算 + DB/HTTP 核验 | bond 1,800,000；D_OPERATING 20,000；escrow 0；reservation CONSUMED |  |
| 10 | 2027-07-05T09:00:00+00:00 | service | system | 核对绑定合约：固定版仍 ACTIVE/NOT_ACCEPTED 不付款；跟随版与奖励合约各付一次（5,000,000 / 200,000） | 生产合约调度 + GET /information/contracts/{id}/attestation-bindings | JIA 5,810,000；YI 1,951,000；B 869,000；follow SETTLED, fixed ACTIVE |  |
| 11 | 2027-07-06T09:00:00+00:00 | player | user:b | D201 重复投递：同键重放、对已更正 p1 以新键重提（NO_REVIEW 不扣款）、对生效更正再挑战（409） | POST /information/attestation/cases/{id}/challenges | challenge 行数 1→2（NO_REVIEW 无押金）；ledger/adapter/余额不变；新挑战 409 |  |
| 12 | 2027-07-06T09:00:00+00:00 | system | system | 结算后再重启并静默观察 ≥2 个调度周期 | env.restart_server(); observe_quiet | adapter_calls/claims/rule 事件/余额均不变（无重复复核或付款） |  |
| 13 | 2027-07-06T09:00:00+00:00 | observe | observe | 核对信用/担保：self 可见 6×NOT_FOUND+1×FOUND、1 OVERTURNED+1 NO_REVIEW；public 0 记录；unknown exposure 不显示为 0 | GET /information/credit/{subject}; /information/credit/{service}/guarantees | self/client/public 与显式 case_ids 权限均符合预期；无动机/欺诈标签 |  |
| 14 | 2027-12-13T09:00:00+00:00 | service | system | D361 责任期结束：案件关闭；关案后再挑战被拒绝（409） | 生产认证 tick + POST /information/attestation/cases/{id}/challenges | status=CLOSED, closed_at=D361, guarantee_reserved=0；余额保持终值 |  |

## 旧场景参数（允许迟到追索分支）

```json
{
  "JIA_initial": 2000000.0,
  "YI_initial": 6000000.0,
  "B_initial": 500000.0,
  "retainer": 1000000.0,
  "case_fee": 50000.0,
  "guarantee_limit": 200000.0,
  "bond_funded": 2000000.0,
  "training_fee": 50000.0,
  "chat_intro_fee": 1000.0,
  "challenge_deposit": 100000.0,
  "overturn_payout": 120000.0,
  "overturn_client_share": 60000.0,
  "overturn_service_fee": 20000.0,
  "breach_amount": 5000000.0,
  "reward_amount": 200000.0,
  "final_cash": {
    "user:jia": 5810000.0,
    "user:yi": 1951000.0,
    "user:b": 869000.0,
    "registry:default:bond": 1800000.0,
    "registry:default:operating": 50000.0,
    "registry:review:operating": 20000.0
  },
  "fixed_contract": "0dc85af4-0496-4977-a730-a3e7b65d0df3",
  "follow_contract": "466152fa-e1d8-465d-a448-712a99310384",
  "reward_contract": "d3dbab52-4589-47cf-b47d-d394f9388300",
  "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d",
  "p1": "4801a015-c48b-4d33-84db-2b82748ffb48",
  "corrected_claim": "c0af2d45-0a1a-4240-a073-d763d9ee8158"
}
```

## 账本与账户（真实 SQLite）

| 账户 | 类型 | 现金 |
|---|---|---|
| attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow | escrow | 0.0 |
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
| registry:default:bond | service | 1800000.0 |
| registry:default:operating | service | 50000.0 |
| registry:review:bond | service | 0.0 |
| registry:review:operating | service | 20000.0 |
| user:b | user | 869000.0 |
| user:informant | user | 100000.0 |
| user:informant2 | user | 100000.0 |
| user:informant3 | user | 100000.0 |
| user:jia | user | 5810000.0 |
| user:mallory | user | 100000.0 |
| user:reporter | user | 100000.0 |
| user:sponsor | user | 0.0 |
| user:yi | user | 1951000.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|
| 2026-12-17T13:22:56.677700+00:00 | user:sponsor | CASH | -2000000.0 | d92de178-b264-48eb-81bb-8b87be97a756 |
| 2026-12-17T13:22:56.677700+00:00 | registry:default:bond | CASH | 2000000.0 | d92de178-b264-48eb-81bb-8b87be97a756 |
| 2026-12-17T13:22:56.720861+00:00 | user:jia | CASH | -1000000.0 | c4d9ed22-81ac-4bd0-86f8-34e4b144213a |
| 2026-12-17T13:22:56.720861+00:00 | user:yi | CASH | 1000000.0 | c4d9ed22-81ac-4bd0-86f8-34e4b144213a |
| 2026-12-17T13:22:56.755320+00:00 | user:jia | CASH | -50000.0 | attestation-pay:d56d9b12-a2b8-54f5-a569-7dabc91dbfba |
| 2026-12-17T13:22:56.755320+00:00 | attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow | CASH | 50000.0 | attestation-pay:d56d9b12-a2b8-54f5-a569-7dabc91dbfba |
| 2026-12-17T13:22:57.605303+00:00 | attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow | CASH | -50000.0 | attestation-pay:5621d73e-ccf8-573d-b718-5274eee55f2c |
| 2026-12-17T13:22:57.605303+00:00 | registry:default:operating | CASH | 50000.0 | attestation-pay:5621d73e-ccf8-573d-b718-5274eee55f2c |
| 2026-12-17T13:23:04.276507+00:00 | user:b | CASH | -1000.0 | 83daeab9-a432-4908-8666-afa0d0a87934 |
| 2026-12-17T13:23:04.276507+00:00 | user:yi | CASH | 1000.0 | 83daeab9-a432-4908-8666-afa0d0a87934 |
| 2026-12-17T13:23:04.338688+00:00 | user:yi | CASH | -50000.0 | afd122ae-1144-4aad-acac-6fbd7e3424eb |
| 2026-12-17T13:23:04.338688+00:00 | user:b | CASH | 50000.0 | afd122ae-1144-4aad-acac-6fbd7e3424eb |
| 2026-12-17T13:23:04.534910+00:00 | user:b | CASH | -100000.0 | attestation-pay:dea2a2a5-4c13-59b5-9dee-975ad024e7b7 |
| 2026-12-17T13:23:04.534910+00:00 | attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow | CASH | 100000.0 | attestation-pay:dea2a2a5-4c13-59b5-9dee-975ad024e7b7 |
| 2026-12-17T13:23:05.722793+00:00 | attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow | CASH | -100000.0 | attestation-pay:16a92074-4e60-5350-96a4-e8d6d320f12f |
| 2026-12-17T13:23:05.722793+00:00 | user:b | CASH | 100000.0 | attestation-pay:16a92074-4e60-5350-96a4-e8d6d320f12f |
| 2026-12-17T13:23:05.724793+00:00 | registry:default:bond | CASH | -20000.0 | attestation-pay:9a51ef82-d919-5764-ab8c-fdb4aa815e34 |
| 2026-12-17T13:23:05.724793+00:00 | registry:review:operating | CASH | 20000.0 | attestation-pay:9a51ef82-d919-5764-ab8c-fdb4aa815e34 |
| 2026-12-17T13:23:05.724793+00:00 | registry:default:bond | CASH | -120000.0 | attestation-pay:265aa385-95b2-548b-be7b-2a86ab6b2a98 |
| 2026-12-17T13:23:05.724793+00:00 | user:b | CASH | 120000.0 | attestation-pay:265aa385-95b2-548b-be7b-2a86ab6b2a98 |
| 2026-12-17T13:23:05.725795+00:00 | registry:default:bond | CASH | -60000.0 | attestation-pay:9b2d22a4-dffe-5ee9-a9a7-5316dad06938 |
| 2026-12-17T13:23:05.725795+00:00 | user:jia | CASH | 60000.0 | attestation-pay:9b2d22a4-dffe-5ee9-a9a7-5316dad06938 |
| 2026-12-17T13:23:05.744842+00:00 | user:yi | CASH | -5000000.0 | d759a16e-23f1-4a77-a6d7-cdd9d180cea0 |
| 2026-12-17T13:23:05.744842+00:00 | user:jia | CASH | 5000000.0 | d759a16e-23f1-4a77-a6d7-cdd9d180cea0 |
| 2026-12-17T13:23:05.764026+00:00 | user:jia | CASH | -200000.0 | 615872c8-8dea-40d3-8005-712622d3988b |
| 2026-12-17T13:23:05.764026+00:00 | user:b | CASH | 200000.0 | 615872c8-8dea-40d3-8005-712622d3988b |

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "218e5ad0-23ce-4077-883d-13a9021ae340", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "218e5ad0-23ce-4077-883d-13a9021ae340", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "f8c74ad3-3713-4040-bd59-3f5a3c4b02d5", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "f8c74ad3-3713-4040-bd59-3f5a3c4b02d5", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "4700de4b-1e54-4828-bf2c-2e8e1191de1d", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "4700de4b-1e54-4828-bf2c-2e8e1191de1d", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "af763dee-1789-42a2-b166-026583cf7b44", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "af763dee-1789-42a2-b166-026583cf7b44", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 3529f9da-c446-4029-8e0c-9fdbf55525ed | {"contract_id": "3529f9da-c446-4029-8e0c-9fdbf55525ed", "created_at": "2026-12-17T09:00:00Z", "kind": "SERVICE", "parties": ["user:sponsor", "registry:default:bond"], "required_signers": ["user:sponsor"], "terms": {"n... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 3529f9da-c446-4029-8e0c-9fdbf55525ed | {"contract_id": "3529f9da-c446-4029-8e0c-9fdbf55525ed", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:sponsor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 3529f9da-c446-4029-8e0c-9fdbf55525ed | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "3529f9da-c446-4029-8e0c-9fdbf55525ed"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SETTLED | 3529f9da-c446-4029-8e0c-9fdbf55525ed | {"completes_contract": true, "contract_id": "3529f9da-c446-4029-8e0c-9fdbf55525ed", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:00:00Z", "settlement_event_id": "d92de178-b264-48eb-81bb-8b87be... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 9c0c8cde-d4ac-46e2-bd20-1720f2c65651 | {"contract_id": "9c0c8cde-d4ac-46e2-bd20-1720f2c65651", "created_at": "2026-12-17T09:00:00Z", "kind": "SERVICE", "parties": ["user:jia", "user:yi"], "required_signers": ["user:jia", "user:yi"], "terms": {"transfers": ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 9c0c8cde-d4ac-46e2-bd20-1720f2c65651 | {"contract_id": "9c0c8cde-d4ac-46e2-bd20-1720f2c65651", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:jia"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 9c0c8cde-d4ac-46e2-bd20-1720f2c65651 | {"contract_id": "9c0c8cde-d4ac-46e2-bd20-1720f2c65651", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:yi"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 9c0c8cde-d4ac-46e2-bd20-1720f2c65651 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "9c0c8cde-d4ac-46e2-bd20-1720f2c65651"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SETTLED | 9c0c8cde-d4ac-46e2-bd20-1720f2c65651 | {"completes_contract": true, "contract_id": "9c0c8cde-d4ac-46e2-bd20-1720f2c65651", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:00:00Z", "settlement_event_id": "c4d9ed22-81ac-4bd0-86f8-34e4b1... |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:jia", "mode": "PERIODIC", "object_ref": "business:non-compete-180d", "quote_id": "885fbd1d-aaa1-4a93-972f-44c4b91ae27c", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 50000.0, "guarantee_limit": 200000.0, "quote_id": "885fbd1d-aaa1-4a93-972f-44c4b91ae27c", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 50000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": null, "from_account": "user:jia", "kind": "FEE_ESCROW", "payment_key": "case:17f70d36-110a-461b-ac55-a66ddd84b93d:fee_escrow", "to... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_deadline": null, "client_id": "user:jia", "close_at": "2027-12-12T09:00:00+00:00", "fee": 50000.0, "fee_payer": "user:jia", "guarantee_limit": 200000.0, "... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 200000.0, "bond_account": "registry:default:bond", "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "de0c76ec30f402068fbf4860566ec8e26578e32ffba104abe418c8ca62a40800", "material_id": "3580ae0f-c6d8-468c-8acd-e084d1b49930", "replaces_material_id": null, "s... |
| 2027-01-16T09:00:00+00:00 | attestation.payment |  | {"amount": 50000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": null, "from_account": "attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow", "kind": "FEE_RELEASE", "payment_key": "case:... |
| 2027-01-16T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "PERIODIC", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "conflic... |
| 2027-02-15T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "PERIODIC", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "conflic... |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_CREATED | 0dc85af4-0496-4977-a730-a3e7b65d0df3 | {"contract_id": "0dc85af4-0496-4977-a730-a3e7b65d0df3", "created_at": "2027-02-15T09:00:00Z", "kind": "RULES", "parties": ["user:yi", "user:jia"], "required_signers": ["user:yi", "user:jia"], "terms": {"attestation_bi... |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 0dc85af4-0496-4977-a730-a3e7b65d0df3 | {"contract_id": "0dc85af4-0496-4977-a730-a3e7b65d0df3", "signed_at": "2027-02-15T09:00:00Z", "signer": "user:yi"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 0dc85af4-0496-4977-a730-a3e7b65d0df3 | {"contract_id": "0dc85af4-0496-4977-a730-a3e7b65d0df3", "signed_at": "2027-02-15T09:00:00Z", "signer": "user:jia"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 0dc85af4-0496-4977-a730-a3e7b65d0df3 | {"activated_at": "2027-02-15T09:00:00Z", "contract_id": "0dc85af4-0496-4977-a730-a3e7b65d0df3"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_CREATED | 466152fa-e1d8-465d-a448-712a99310384 | {"contract_id": "466152fa-e1d8-465d-a448-712a99310384", "created_at": "2027-02-15T09:00:00Z", "kind": "RULES", "parties": ["user:yi", "user:jia"], "required_signers": ["user:yi", "user:jia"], "terms": {"attestation_bi... |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 466152fa-e1d8-465d-a448-712a99310384 | {"contract_id": "466152fa-e1d8-465d-a448-712a99310384", "signed_at": "2027-02-15T09:00:00Z", "signer": "user:yi"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 466152fa-e1d8-465d-a448-712a99310384 | {"contract_id": "466152fa-e1d8-465d-a448-712a99310384", "signed_at": "2027-02-15T09:00:00Z", "signer": "user:jia"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 466152fa-e1d8-465d-a448-712a99310384 | {"activated_at": "2027-02-15T09:00:00Z", "contract_id": "466152fa-e1d8-465d-a448-712a99310384"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_CREATED | d3dbab52-4589-47cf-b47d-d394f9388300 | {"contract_id": "d3dbab52-4589-47cf-b47d-d394f9388300", "created_at": "2027-02-15T09:00:00Z", "kind": "RULES", "parties": ["user:jia", "user:b"], "required_signers": ["user:jia", "user:b"], "terms": {"attestation_bind... |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_SIGNED | d3dbab52-4589-47cf-b47d-d394f9388300 | {"contract_id": "d3dbab52-4589-47cf-b47d-d394f9388300", "signed_at": "2027-02-15T09:00:00Z", "signer": "user:jia"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_SIGNED | d3dbab52-4589-47cf-b47d-d394f9388300 | {"contract_id": "d3dbab52-4589-47cf-b47d-d394f9388300", "signed_at": "2027-02-15T09:00:00Z", "signer": "user:b"} |
| 2027-02-15T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | d3dbab52-4589-47cf-b47d-d394f9388300 | {"activated_at": "2027-02-15T09:00:00Z", "contract_id": "d3dbab52-4589-47cf-b47d-d394f9388300"} |
| 2027-03-17T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "PERIODIC", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "conflic... |
| 2027-04-16T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "PERIODIC", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "conflic... |
| 2027-05-16T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "PERIODIC", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "conflic... |
| 2027-06-15T09:00:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "PERIODIC", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "conflic... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "2f798959-1457-4f98-89fc-6673d1afa19f", "created_at": "2027-04-16T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": {"insi... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant", "card_id": "2f798959-1457-4f98-89fc-6673d1afa19f", "created_at": "2027-04-16T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "培训报名表：乙公司三名员工报名“竞争... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:reporter", "card_id": "2f798959-1457-4f98-89fc-6673d1afa19f", "created_at": "2027-04-16T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": "9a580610-3eef-4a8c-98b6-cc6c5d69a534", "risk_roll": ... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "734c2565-873d-47f1-bfd6-a9d552e2c6f7", "created_at": "2027-04-16T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": {"insi... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant2", "card_id": "734c2565-873d-47f1-bfd6-a9d552e2c6f7", "created_at": "2027-04-16T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "付款回单线索：咨询公司向培训讲师支... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "12eeb5f9-4afe-4b87-ac4b-52ad7f4ed758", "created_at": "2027-04-16T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": {"insi... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant3", "card_id": "12eeb5f9-4afe-4b87-ac4b-52ad7f4ed758", "created_at": "2027-04-16T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "匿名线人提供：培训项目内部排班表与... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "2f798959-1457-4f98-89fc-6673d1afa19f", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "ae707cff-f650-45fa-8a90-b74e6270328a", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:informant",... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "2f798959-1457-4f98-89fc-6673d1afa19f", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "3e296fbb-5035-4b0e-8ff1-6d501ca10f58", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:reporter", ... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "734c2565-873d-47f1-bfd6-a9d552e2c6f7", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "3cf796a9-3018-4463-8944-3192036ae6d3", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:informant2"... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "12eeb5f9-4afe-4b87-ac4b-52ad7f4ed758", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "17d3cec6-5184-48b3-bc30-846cb2c4eb96", "delivery_reason": "PURCHASED", "from_actor_id": "user:informant3", "t... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_OWNERSHIP_GRANTED |  | {"card_id": "12eeb5f9-4afe-4b87-ac4b-52ad7f4ed758", "granted_at": "2027-04-16T09:00:00Z", "granter_id": "user:informant3", "to_user_id": "user:b"} |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "created_at": "2027-04-16T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "DISCLOSURE", "symbols": ["YI"], "tags": ["late-report"], "truth_payload": ... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "created_at": "2027-04-16T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "正式公告：本季度合规培训采购完成。", "varia... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "9985007a-708f-4ddb-a07b-2fbbe13acd22", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "19b82bc4-5e10-4fb4-b232-1140540f3f7a", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "51877d1a-20c2-434e-b1c7-f4d997343fd8", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "e4877a08-2e23-4e26-a02d-355de41fd604", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "2b5b8bfd-1c58-4537-a84f-873a09e0dedf", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "1c69fc01-315b-4bc9-9163-e3c3809de2e5", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "d051577a-fce0-4992-821a-285cdd228eb4", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "c4668d0e-a501-4817-8abb-82d39fdfbc0c", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "6c42eb48-4ff3-4394-8f4c-25176fa93e7b", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "4aa7fbcd-4d2a-4a9c-876d-fc774af1d0d0", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "c07fc33f-e66a-4cd9-8cec-41c5ebb92947", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "e936e52c-af63-4af0-b773-9ed95c4e1001", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "ba66c08a-92dc-463c-ae42-21ba6f207ad9", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "4d8a29e5-fe1e-458f-ab68-ec4ce2c7359a", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "ee893297-14f3-4ab5-a971-78f26f140ecc", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "cf66c90c-aeac-4f9d-a9a4-b09ed52ea160", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "d5b04410-a3b7-4fd9-8fed-33cf2e10ba85", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "e098a893-f6c6-4d0e-aa03-c468e30e33d8", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "9890e959-4619-4a95-ae15-2c2b8067ee68", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "ade531c2-7caf-42e4-85cf-5e5f09381013", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "d6b2b775-6827-4de1-83cf-fcc76f1b9c9e", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "763ff9af-bd2d-47aa-a9f4-5a7adbf7205f", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "62351f7e-28cf-48bc-b3a6-baf11e4e7724", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "02180a75-8261-41e9-a4dd-1d5bd82422c4", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "ebee5b15-ac75-464f-9c21-4316b9820b72", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "7612aa96-288f-4023-8483-f5c4b7a52c57", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "c1697cf5-6e83-4f04-ae88-d759dee8ddd2", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "7e1e752a-ced2-48f9-a644-17e0dd52d090", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "cdc92fbd-4274-4c8a-b9bb-c72c7dca192c", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "de17af45-5b98-42f0-9cc3-5e1943bffb17", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "82a4afb9-b336-4e94-978b-891ed454aa3b", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "delivered_at": "2027-04-16T09:00:00Z", "delivery_id": "7af71885-2377-42ae-869b-74de0bcb4210", "delivery_reason": "BROADCAST", "from_actor_id": "system", "to_player_... |
| 2027-04-16T09:00:00+00:00 | EventType.NEWS_BROADCASTED |  | {"broadcast_id": "c1147e66-8068-4917-ac91-203dde3f2cbf", "broadcasted_at": "2027-04-16T09:00:00Z", "card_id": "e3e6deba-87b2-4cac-b07e-1cb159e8e806", "channel": "GLOBAL_MANDATORY", "delivered_count": 32, "variant_id":... |
| 2026-12-17T13:23:04.278507+00:00 | EventType.CHAT_INTRO_FEE_PAID |  | {"fee_cash": 1000.0, "paid_at": "2026-12-17T13:23:04.277508Z", "poor_user_id": "user:b", "rich_user_id": "user:yi", "thread_id": "pm:user:b\|user:yi"} |
| 2026-12-17T13:23:04.281017+00:00 | EventType.CHAT_THREAD_OPENED |  | {"opened_at": "2026-12-17T13:23:04.281017Z", "participant_a": "user:b", "participant_b": "user:yi", "thread_id": "pm:user:b\|user:yi"} |
| 2026-12-17T13:23:04.286024+00:00 | EventType.CHAT_MESSAGE_SENT |  | {"content": "那批培训只是普通客户支持，我们从未向竞争者提供技术支持。", "message_id": "29af67e9-5f25-4ef4-ad56-81146eb78d29", "message_type": "TEXT", "payload": {"anonymous": false, "mentions_contracts": [], "mentions_players": [], "sender_caste... |
| 2026-12-17T13:23:04.293117+00:00 | EventType.CHAT_THREAD_OPENED |  | {"opened_at": "2026-12-17T13:23:04.293117Z", "participant_a": "user:b", "participant_b": "user:informant", "thread_id": "pm:user:b\|user:informant"} |
| 2026-12-17T13:23:04.297114+00:00 | EventType.CHAT_MESSAGE_SENT |  | {"content": "我是培训项目内部人员，报名表和讲师安排均由我经手。", "message_id": "b99444da-10b9-43f7-a205-75e11ef7104c", "message_type": "TEXT", "payload": {"anonymous": false, "mentions_contracts": [], "mentions_players": [], "sender_caste": ... |
| 2027-05-16T09:00:00+00:00 | EventType.CONTRACT_CREATED | ff33ab52-7b02-432f-b324-211531c53cf0 | {"contract_id": "ff33ab52-7b02-432f-b324-211531c53cf0", "created_at": "2027-05-16T09:00:00Z", "kind": "SERVICE", "parties": ["user:yi", "user:b"], "required_signers": ["user:yi", "user:b"], "terms": {"transfers": [{"a... |
| 2027-05-16T09:00:00+00:00 | EventType.CONTRACT_SIGNED | ff33ab52-7b02-432f-b324-211531c53cf0 | {"contract_id": "ff33ab52-7b02-432f-b324-211531c53cf0", "signed_at": "2027-05-16T09:00:00Z", "signer": "user:yi"} |
| 2027-05-16T09:00:00+00:00 | EventType.CONTRACT_SIGNED | ff33ab52-7b02-432f-b324-211531c53cf0 | {"contract_id": "ff33ab52-7b02-432f-b324-211531c53cf0", "signed_at": "2027-05-16T09:00:00Z", "signer": "user:b"} |
| 2027-05-16T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | ff33ab52-7b02-432f-b324-211531c53cf0 | {"activated_at": "2027-05-16T09:00:00Z", "contract_id": "ff33ab52-7b02-432f-b324-211531c53cf0"} |
| 2027-05-16T09:00:00+00:00 | EventType.CONTRACT_SETTLED | ff33ab52-7b02-432f-b324-211531c53cf0 | {"completes_contract": true, "contract_id": "ff33ab52-7b02-432f-b324-211531c53cf0", "runs_after": null, "runs_before": null, "settled_at": "2027-05-16T09:00:00Z", "settlement_event_id": "afd122ae-1144-4aad-acac-6fbd7e... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "7e6eb70bcfa84fa93c75e60b89e804600f4e1b3006dadf85e5be6056103f3317", "material_id": "d74fe4cb-447f-402b-bad8-880cbae02428", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "acb26e9a742b3daa38aa8b596434614a5894b7d0a37878f64f929702f3662114", "material_id": "cc1b202c-6565-40d8-a62e-13dac8299f54", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "1aff8badbbc61ca06d6bbf53d4c2db1948dbeef13ca35115f4082789d89ac257", "material_id": "21493c4a-bae5-464b-8cad-245e0c579608", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "524c89a7009481eeedf917d730875d60343887ab973477d7b18538e7958140f0", "material_id": "d050fa0b-68d8-414f-844c-802f30205d68", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "163fbb5eab769ee7069ee229a4106406e4962510c318d228fa51051dbc181bcc", "material_id": "78d14031-0ecc-4d0b-9245-0581109a1aa5", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "d6a1e51e8b9d14e9788b42ccdac139445537d8069a139eb1c770da044450339b", "material_id": "055d33e9-0958-4c83-9318-d6e791dd53c5", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "1357b6ce9ef3414269d0e1bb8fe0210569d754a7c94694343a973230fbbc0a5c", "material_id": "18fcd81c-3595-48e0-b12a-67885263ceee", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "8d9bc04ddd2f3b814e5de67d65a22a92fc43d39e282c9ad25ae6d9116280abbb", "material_id": "5b4de745-a693-4f92-882c-33138a3c6bc3", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "197c57ca7140387f55202de82cbbe690ba86905d0e0bc1d64a53b685403cb6ea", "material_id": "83c01261-5947-453f-be82-eb5e626c3ca0", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "7c07412a2609a1601eacf19d2c639bf38ded121ecdd775aac4bdd165128c062c", "material_id": "05fb5a2f-8680-4cce-9d41-c4d93e68b1ff", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "a794e0abd97c32650767d02316a65ef815706973924a9bc6eb483f9c42407d76", "material_id": "304dfec6-fb7a-4718-af81-718f6c9bd335", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.material_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "digest": "0e0f3a152b8e906d296a565ee8288387151cfcfed44f53b221dc9f75ecb24b5a", "material_id": "0ab0b9bb-76b7-4a56-9a99-e4cf80150656", "replaces_material_id": null, "s... |
| 2027-07-05T09:00:00+00:00 | attestation.payment |  | {"amount": 100000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "from_account": "user:b", "kind": "CHALLENGE_DEPOSIT", "payment_key": "challenge:fbe3fa48... |
| 2027-07-05T09:00:00+00:00 | attestation.challenge_submitted |  | {"appeal_of": null, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "claim_id": "4801a015-c48b-4d33-84db-2b82748ffb48", "deposit_amount": 100000.0, "late_evid... |
| 2027-07-05T09:00:00+00:00 | attestation.claim_corrected |  | {"basis": {"adapter_id": "offline:deterministic", "basis": "independent_review", "caveat": "independent review limited to materials authorised to the reviewer under the accepted proposition", "conflict": false, "filed... |
| 2027-07-05T09:00:00+00:00 | attestation.challenge_ruled |  | {"appeal_deadline": null, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "conclusion": "FOUND", "final": true, "new_claim_id": "c0af2d45-0a1a-4240-a073-d763d... |
| 2027-07-05T09:00:00+00:00 | attestation.payment |  | {"amount": 100000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "from_account": "attestation:case:17f70d36-110a-461b-ac55-a66ddd84b93d:escrow", "kind": "... |
| 2027-07-05T09:00:00+00:00 | attestation.payment |  | {"amount": 20000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "from_account": "registry:default:bond", "kind": "REVIEW_FEE", "payment_key": "challenge:f... |
| 2027-07-05T09:00:00+00:00 | attestation.payment |  | {"amount": 120000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "from_account": "registry:default:bond", "kind": "GUARANTEE_PAYOUT", "payment_key": "chal... |
| 2027-07-05T09:00:00+00:00 | attestation.payment |  | {"amount": 60000.0, "case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "fbe3fa48-0a39-4cbc-9bd7-01679f18ebe2", "from_account": "registry:default:bond", "kind": "CLIENT_SHARE", "payment_key": "challenge... |
| 2027-07-05T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 466152fa-e1d8-465d-a448-712a99310384 | {"completes_contract": true, "condition_evidence": {"comparisons": [{"left": {"var": "attestation:61cfb0998d72a0d9548dfcb37a2da34949a1a25a322887a8d2dfe6874215d1e2"}, "left_value": "ACCEPTED", "op": "==", "result": tru... |
| 2027-07-05T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | d3dbab52-4589-47cf-b47d-d394f9388300 | {"completes_contract": true, "condition_evidence": {"comparisons": [{"left": {"var": "attestation:61cfb0998d72a0d9548dfcb37a2da34949a1a25a322887a8d2dfe6874215d1e2"}, "left_value": "ACCEPTED", "op": "==", "result": tru... |
| 2027-07-06T09:00:00+00:00 | attestation.challenge_submitted |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "5e9ccf24-eb7b-4f5f-b4c2-a8b77f8ea8d6", "claim_id": "4801a015-c48b-4d33-84db-2b82748ffb48", "late": false, "no_review": true} |
| 2027-07-06T09:00:00+00:00 | attestation.challenge_ruled |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "challenge_id": "5e9ccf24-eb7b-4f5f-b4c2-a8b77f8ea8d6", "deposit_paid": false, "final": true, "reason": "the challenged statement is no longer active", "ruling": "NO... |
| 2027-12-13T09:00:00+00:00 | attestation.case_closed |  | {"case_id": "17f70d36-110a-461b-ac55-a66ddd84b93d", "reason": "responsibility period ended; case closed"} |

## 数据表计数

```json
{
  "accounts": 28,
  "attestation_adapter_calls": 7,
  "attestation_bond_reservations": 1,
  "attestation_cases": 1,
  "attestation_challenges": 2,
  "attestation_claims": 7,
  "attestation_decisions": 7,
  "attestation_materials": 14,
  "attestation_payments": 7,
  "attestation_quotes": 1,
  "attestation_reviews": 1,
  "attestation_services": 2,
  "auth_claims": 9,
  "chat_intro_fee_quotes": 0,
  "chat_messages": 2,
  "chat_threads": 2,
  "company_disclosures": 0,
  "company_facts": 0,
  "company_history": 7,
  "contract_agent_context": 0,
  "contracts": 6,
  "events": 126,
  "game_meta": 0,
  "ledger_entries": 26,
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
  "orders": 168,
  "positions": 58,
  "proposals": 0,
  "request_idempotency": 8,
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
