# 正式房间验收记录：room-seventh-guarantee

- 房间：`seventh-7513e680ce`（隔离临时目录）
- 生成时间：2026-12-17T13:23:52.158792+00:00
- 驱动方式：经济动作均经 HTTP 应用入口 + 生产调度（真实 RoomManager 启停）。受控时钟与离线机器人/模型 adapter 见 room_scenario_support.py。

## 一、局内动作与自动动作

| # | 局内时刻 | 类别 | 行动人 | 动作 | 正式入口/驱动 | 结果 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 2026-12-17T09:00:00+00:00 | player | user:guarantor | 注册玩家担保机构 agency:guarantor（零余额 bond/operating），再用自有资金经真实合约转入 15,000 保证金 | POST /information/attestation/services; /contracts/* | operator=85,000; bond=15,000; operating=0; 新账户由注册创建（无凭空资金） |  |
| 2 | 2026-12-17T09:00:00+00:00 | player | user:creditor | 创建并激活 6 笔真实 RULES 贷款（B1-B6），向担保机构逐笔委托担保并接受报价 | POST /contracts/*; POST /information/attestation/requests + /respond + /accept | 放款 6 笔共 12,500（生产调度自动执行 disburse）；6 案预占 12,500，可用 2,500；fee 6×100 托管 |  |
| 3 | 2026-12-17T09:04:00+00:00 | player | user:creditor | B4 EXCEPTION 案提交带 trigger 的初步说明材料 | POST /information/attestation/cases/{B4}/materials | 生产认证周期自动调用离线适配器 1 次并签发 initial NOT_FOUND：1da49287-2a35-4dcb-b3be-2d3ae4d9604a |  |
| 4 | 2026-12-17T09:05:00+00:00 | player | user:bank | 第七笔担保请求 5,000（真实保证金仅余 2,500）被拒；同条款 allow_degrade_guarantee=true 后按 2,500 成交 | POST /information/attestation/requests + /respond(409) + /requests + /accept | full 5,000 → 409（available 2500 / requested 5000）；degraded quote 2,500；case=d60889b8-175b-4704-b4c3-934810f1772d；7 案预占 15,000，可用 0 |  |
| 5 | 2026-12-17T09:15:00+00:00 | service | system | 09:12 三借款人全额转出、债权人支付调查费；09:15 生产调度执行六笔还款规则 | POST /contracts/* 结算 + 生产 ContractRuleScheduler 规则批 | B1-B3 SETTLED（收回 6,000）；B4-B6 DEFAULTED（资金不足，真实违约）；B7 未到期仍 ACTIVE |  |
| 6 | 2026-12-17T09:16:00+00:00 | player | user:creditor | B4 挑战：生产调度自动复核（非手工 review），更正为 FOUND/CORRECTION v2；原声明保留但 SUPERSEDED | POST /information/attestation/cases/{B4}/challenges；复核由生产 tick 自动执行 | challenge=c46d096a-e685-4333-92f8-7b021dcc9782 OVERTURNED；payout 2,400→CREDITOR；review_fee 100；deposit 300 退回；bond consumed 2,500 |  |
| 7 | 2026-12-17T09:17:00+00:00 | player | user:creditor | B4 复核后重复提交 trigger 材料 | POST /information/attestation/cases/{B4}/materials | 材料记录成功，但不产生第二次意见/适配器调用/更正（重复触发幂等） |  |
| 8 | 2026-12-17T09:22:00+00:00 | player | user:b | 搜集私人情报/公开简报、真实私信、声明与三份证据包（前六笔/第七笔/公开简报） | NewsService 输入种子 + /chat/pm/* + /information/evidence/declarations\|packs | pack_prior=bb025438-789b-5b8f-93e1-dcd9408883b3；pack_seventh=be9aa1c7-5f09-56f3-9836-2cc630849a75；REVIEWER_ONLY 线人身份底稿与工作底稿 withheld |  |
| 9 | 2026-12-17T09:35:00+00:00 | player | user:b | B5 与 B6 在同一时刻提交同一证据包的挑战（各押金 300），B5 同键重放 | POST /information/attestation/cases/{B5\|B6}/challenges {pack_id, adapter_signals} | b5=574c2471-0cb1-44bd-b21d-0e696fa668de, b6=3d82f41b-e313-477a-ab29-b28affc90da4 均 OPEN；investigator=99600.0；未触发复核/适配器（NO_OBJECTION 等截止） |  |
| 10 | 2026-12-17T10:30:00+00:00 | service | system | 10:30 生产周期：B1-B3 程序性通过；B5/B6 两个并发挑战同周期独立复核 OVERTURNED 并各付 1,900；六案关闭 | 生产认证 tick + 共享保证金账户真实支付 | adapter_calls=4；bond=8,500（B7 仍预占 2,500，可用 6,000）；B7 尚未复核 |  |
| 11 | 2026-12-17T10:50:00+00:00 | player | user:b | B7 于 10:50（截止 11:39 前）提交挑战与押金 300；B7 贷款已违约 | POST /information/attestation/cases/{B7}/challenges | challenge=43fb479a-62b3-45cc-be37-6e4db88a5acb OPEN；investigator=99,900；B7 案 CHALLENGED、无声明 |  |
| 12 | 2026-12-17T11:00:00+00:00 | player | user:guarantor | B7 挑战受理后开始退出（begin-exit）：新委托 503，既有 B7 案继续可读/待复核；重复退出幂等 | POST /information/attestation/services/agency:guarantor/begin-exit | status=EXITING；无资金移动（仅记录 service_exiting 事件）；B7 仍 CHALLENGED/待复核；5,000 新单 503 |  |
| 13 | 2026-12-17T11:40:00+00:00 | service | system | 11:40 B7 截止复核（服务 EXITING，既有案照常处理）：FOUND/OVERTURNED，支付 BANK 2,400、复核费 100、押金退回；B7 关闭 | 生产认证 tick + 共享保证金支付 | adapter_calls=5；bond=6,000；BANK=97,300；CREDITOR=98,900；总现金守恒 1,500,000 |  |
| 14 | 2026-12-17T11:42:00+00:00 | player | user:guarantor | 完成退出（complete-exit）：status=TERMINATED；重复调用幂等；新委托 503；TERMINATED 后再 begin-exit 409 | POST /information/attestation/services/agency:guarantor/complete-exit | 无资金移动；bond/operating/reviewer 仍 6,000/700/400 |  |
| 15 | 2026-12-17T11:42:00+00:00 | system | system | 退出完成后重启服务（停房+重建 client+重开）：服务仍 TERMINATED，旧案/声明/付款/余额保持 | env.restart_server(); GET /information/attestation/services/{id} | 重启后新委托仍 503；adapter_calls=5；余额不变；B7 案仍可读 |  |
| 16 | 2026-12-17T11:42:00+00:00 | observe | observe | 多视角披露：本人 7 案；BANK 仅 B7；CREDITOR 仅 B1-B6；旁观者 PUBLIC_ONLY 无 case_id；借款人本人见自己的违约与声明；unknown 不为 0 | GET /information/credit/{subject}; GET /information/credit/{service}/guarantees; GET services/{id} | 权限/披露范围全部符合；total_exposure=unknown；无统一评分/动机标签；读取未触发经济变动或适配器 |  |

## 旧场景参数与结果

```json
{
  "opening_cash_per_account": 100000.0,
  "accounts": 15,
  "bond_endowment": 15000.0,
  "service_fee": 100.0,
  "deposit": 300.0,
  "review_fee": 100.0,
  "b7_requested": 5000.0,
  "b7_granted": 2500.0,
  "b7_uncovered_exposure": 2500.0,
  "cases": {
    "B1": "d6afa98a-2a14-4cda-987f-a8f99a86dfe3",
    "B2": "805f5d8d-dce2-48a9-a6ab-f77248da6d6e",
    "B3": "b27933c0-f328-4ac0-8bd1-7b341beca1ea",
    "B4": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa",
    "B5": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5",
    "B6": "2f04c78b-facc-4b42-b4ec-3b5c972d1554",
    "B7": "d60889b8-175b-4704-b4c3-934810f1772d"
  },
  "b4_original_claim": "1da49287-2a35-4dcb-b3be-2d3ae4d9604a",
  "b4_correction_claim": "52eb9013-9465-422f-b033-45cbcf11b77d",
  "b5_claim": "bb038cc4-245a-4b9e-b06d-84022daa39fe",
  "b6_claim": "87889cdc-fc83-47ba-8c08-5763b04dd5ea",
  "b7_claim": "c0cb19b8-44db-494a-ae01-b094b451ce6e",
  "challenges": {
    "B4": "c46d096a-e685-4333-92f8-7b021dcc9782",
    "B5": "574c2471-0cb1-44bd-b21d-0e696fa668de",
    "B6": "3d82f41b-e313-477a-ab29-b28affc90da4",
    "B7": "43fb479a-62b3-45cc-be37-6e4db88a5acb"
  },
  "exit": {
    "begin": "EXITING",
    "complete": "TERMINATED",
    "after_restart": "TERMINATED"
  },
  "final_cash": {
    "user:bank": 97300.0,
    "user:creditor": 98900.0,
    "user:guarantor": 85000.0,
    "user:investor": 100000.0,
    "user:b": 100200.0,
    "user:enterprise": 0.0,
    "user:borrower_a": 100000.0,
    "user:borrower_b": 100000.0,
    "user:borrower_c": 0.0,
    "user:borrower_d": 0.0,
    "user:supplier": 411500.0,
    "agency:guarantor:bond": 6000.0,
    "agency:guarantor:operating": 700.0,
    "registry:review:operating": 400.0,
    "user:mallory": 100000.0
  },
  "scenario_cash_total": 1500000.0,
  "adapter_calls": 5
}
```

## 账本与账户（真实 SQLite）

| 账户 | 类型 | 现金 |
|---|---|---|
| agency:guarantor:bond | service | 6000.0 |
| agency:guarantor:operating | service | 700.0 |
| attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow | escrow | 0.0 |
| attestation:case:805f5d8d-dce2-48a9-a6ab-f77248da6d6e:escrow | escrow | 0.0 |
| attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow | escrow | 0.0 |
| attestation:case:b27933c0-f328-4ac0-8bd1-7b341beca1ea:escrow | escrow | 0.0 |
| attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow | escrow | 0.0 |
| attestation:case:d6afa98a-2a14-4cda-987f-a8f99a86dfe3:escrow | escrow | 0.0 |
| attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow | escrow | 0.0 |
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
| registry:review:operating | service | 400.0 |
| user:b | user | 100200.0 |
| user:bank | user | 97300.0 |
| user:borrower_a | user | 100000.0 |
| user:borrower_b | user | 100000.0 |
| user:borrower_c | user | 0.0 |
| user:borrower_d | user | 0.0 |
| user:creditor | user | 98900.0 |
| user:enterprise | user | 0.0 |
| user:guarantor | user | 85000.0 |
| user:informant | user | 100000.0 |
| user:informant2 | user | 100000.0 |
| user:investor | user | 100000.0 |
| user:mallory | user | 100000.0 |
| user:reporter | user | 100000.0 |
| user:supplier | user | 411500.0 |

## 分录（真实 SQLite）

| 时间 | 账户 | 资产 | 数量 | 事件 |
|---|---|---|---|---|
| 2026-12-17T13:23:38.057057+00:00 | user:guarantor | CASH | -15000.0 | 42f806e9-14a0-40c5-9eaf-44d45fb08ac7 |
| 2026-12-17T13:23:38.057057+00:00 | agency:guarantor:bond | CASH | 15000.0 | 42f806e9-14a0-40c5-9eaf-44d45fb08ac7 |
| 2026-12-17T13:23:38.627485+00:00 | user:creditor | CASH | -2000.0 | 1bf2113e-2746-49ec-9028-66e8d975d5b0 |
| 2026-12-17T13:23:38.627485+00:00 | user:borrower_a | CASH | 2000.0 | 1bf2113e-2746-49ec-9028-66e8d975d5b0 |
| 2026-12-17T13:23:38.707822+00:00 | user:creditor | CASH | -2000.0 | 0d4bdf6e-b2c3-40e7-9f7a-c0258b065801 |
| 2026-12-17T13:23:38.707822+00:00 | user:borrower_a | CASH | 2000.0 | 0d4bdf6e-b2c3-40e7-9f7a-c0258b065801 |
| 2026-12-17T13:23:38.714263+00:00 | user:creditor | CASH | -2000.0 | ecef78ac-cce9-409f-91aa-7faa64cabc36 |
| 2026-12-17T13:23:38.714263+00:00 | user:borrower_d | CASH | 2000.0 | ecef78ac-cce9-409f-91aa-7faa64cabc36 |
| 2026-12-17T13:23:38.720913+00:00 | user:creditor | CASH | -2500.0 | fd7b2cb5-37e0-4c04-b657-e0d38c26475c |
| 2026-12-17T13:23:38.720913+00:00 | user:borrower_c | CASH | 2500.0 | fd7b2cb5-37e0-4c04-b657-e0d38c26475c |
| 2026-12-17T13:23:38.726928+00:00 | user:creditor | CASH | -2000.0 | 6c0dfcd3-de39-4f50-98e4-65d8e873b1b8 |
| 2026-12-17T13:23:38.726928+00:00 | user:borrower_b | CASH | 2000.0 | 6c0dfcd3-de39-4f50-98e4-65d8e873b1b8 |
| 2026-12-17T13:23:38.734000+00:00 | user:creditor | CASH | -2000.0 | dc994eb3-77bb-4721-a295-3f43eee53f5c |
| 2026-12-17T13:23:38.734000+00:00 | user:borrower_d | CASH | 2000.0 | dc994eb3-77bb-4721-a295-3f43eee53f5c |
| 2026-12-17T13:23:38.949522+00:00 | user:creditor | CASH | -100.0 | attestation-pay:81a64d7a-5807-5e64-8197-b6d73a3d98d8 |
| 2026-12-17T13:23:38.949522+00:00 | attestation:case:d6afa98a-2a14-4cda-987f-a8f99a86dfe3:escrow | CASH | 100.0 | attestation-pay:81a64d7a-5807-5e64-8197-b6d73a3d98d8 |
| 2026-12-17T13:23:38.985456+00:00 | user:creditor | CASH | -100.0 | attestation-pay:4b502220-8cb3-5d18-8524-e1bc3e38c3f3 |
| 2026-12-17T13:23:38.985456+00:00 | attestation:case:805f5d8d-dce2-48a9-a6ab-f77248da6d6e:escrow | CASH | 100.0 | attestation-pay:4b502220-8cb3-5d18-8524-e1bc3e38c3f3 |
| 2026-12-17T13:23:39.022790+00:00 | user:creditor | CASH | -100.0 | attestation-pay:89a17810-9943-54c0-bbe9-19a8b7d29152 |
| 2026-12-17T13:23:39.022790+00:00 | attestation:case:b27933c0-f328-4ac0-8bd1-7b341beca1ea:escrow | CASH | 100.0 | attestation-pay:89a17810-9943-54c0-bbe9-19a8b7d29152 |
| 2026-12-17T13:23:39.058031+00:00 | user:creditor | CASH | -100.0 | attestation-pay:f4d5573e-74fd-590f-acb0-e14401d6342b |
| 2026-12-17T13:23:39.058031+00:00 | attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow | CASH | 100.0 | attestation-pay:f4d5573e-74fd-590f-acb0-e14401d6342b |
| 2026-12-17T13:23:39.089602+00:00 | user:creditor | CASH | -100.0 | attestation-pay:59ea5a52-c8b9-5654-896e-242628f2d521 |
| 2026-12-17T13:23:39.089602+00:00 | attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow | CASH | 100.0 | attestation-pay:59ea5a52-c8b9-5654-896e-242628f2d521 |
| 2026-12-17T13:23:39.123191+00:00 | user:creditor | CASH | -100.0 | attestation-pay:319a18b0-c26b-55bd-9fad-0176b11c32b9 |
| 2026-12-17T13:23:39.123191+00:00 | attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow | CASH | 100.0 | attestation-pay:319a18b0-c26b-55bd-9fad-0176b11c32b9 |
| 2026-12-17T13:23:39.785183+00:00 | attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow | CASH | -100.0 | attestation-pay:6b2cfb08-c76b-5452-bfd5-7c741e9c82cf |
| 2026-12-17T13:23:39.785183+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:6b2cfb08-c76b-5452-bfd5-7c741e9c82cf |
| 2026-12-17T13:23:40.082124+00:00 | user:bank | CASH | -100.0 | attestation-pay:7c1cafa2-a3a8-5615-9647-6b972ef0120f |
| 2026-12-17T13:23:40.082124+00:00 | attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow | CASH | 100.0 | attestation-pay:7c1cafa2-a3a8-5615-9647-6b972ef0120f |
| 2026-12-17T13:23:40.978738+00:00 | user:bank | CASH | -5000.0 | bac48ae2-0311-48dc-beb5-b7ec7393a4d5 |
| 2026-12-17T13:23:40.978738+00:00 | user:enterprise | CASH | 5000.0 | bac48ae2-0311-48dc-beb5-b7ec7393a4d5 |
| 2026-12-17T13:23:41.214705+00:00 | user:borrower_c | CASH | -102500.0 | 32ec3624-1386-4a81-b883-48d18bfee6c7 |
| 2026-12-17T13:23:41.214705+00:00 | user:supplier | CASH | 102500.0 | 32ec3624-1386-4a81-b883-48d18bfee6c7 |
| 2026-12-17T13:23:41.285007+00:00 | user:borrower_d | CASH | -104000.0 | 731f25c8-3e58-447a-9ede-3019b0e56639 |
| 2026-12-17T13:23:41.285007+00:00 | user:supplier | CASH | 104000.0 | 731f25c8-3e58-447a-9ede-3019b0e56639 |
| 2026-12-17T13:23:41.355482+00:00 | user:enterprise | CASH | -105000.0 | b665f544-131e-4dcf-8315-6d32d8ee3b49 |
| 2026-12-17T13:23:41.355482+00:00 | user:supplier | CASH | 105000.0 | b665f544-131e-4dcf-8315-6d32d8ee3b49 |
| 2026-12-17T13:23:41.433242+00:00 | user:creditor | CASH | -200.0 | 42e580fd-7a57-4155-945c-9d7fe0beb5ff |
| 2026-12-17T13:23:41.433242+00:00 | user:b | CASH | 200.0 | 42e580fd-7a57-4155-945c-9d7fe0beb5ff |
| 2026-12-17T13:23:42.009858+00:00 | user:borrower_a | CASH | -2000.0 | 790c8aeb-64c6-4dcf-a7fd-f94f30f2c64d |
| 2026-12-17T13:23:42.009858+00:00 | user:creditor | CASH | 2000.0 | 790c8aeb-64c6-4dcf-a7fd-f94f30f2c64d |
| 2026-12-17T13:23:42.137866+00:00 | user:borrower_a | CASH | -2000.0 | 1e500b9d-a89b-4ec7-827e-442d6b4eba4c |
| 2026-12-17T13:23:42.137866+00:00 | user:creditor | CASH | 2000.0 | 1e500b9d-a89b-4ec7-827e-442d6b4eba4c |
| 2026-12-17T13:23:42.170868+00:00 | user:borrower_b | CASH | -2000.0 | 38f3948a-f294-4673-a8d2-959ded6ba64f |
| 2026-12-17T13:23:42.170868+00:00 | user:creditor | CASH | 2000.0 | 38f3948a-f294-4673-a8d2-959ded6ba64f |
| 2026-12-17T13:23:42.288688+00:00 | user:creditor | CASH | -300.0 | attestation-pay:7252b9e6-0d90-59d7-892f-f943766ca753 |
| 2026-12-17T13:23:42.288688+00:00 | attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow | CASH | 300.0 | attestation-pay:7252b9e6-0d90-59d7-892f-f943766ca753 |
| 2026-12-17T13:23:43.222039+00:00 | attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow | CASH | -300.0 | attestation-pay:c7065884-7ffc-5138-91f1-2a79b67d16a1 |
| 2026-12-17T13:23:43.222039+00:00 | user:creditor | CASH | 300.0 | attestation-pay:c7065884-7ffc-5138-91f1-2a79b67d16a1 |
| 2026-12-17T13:23:43.223037+00:00 | agency:guarantor:bond | CASH | -100.0 | attestation-pay:3b089fdb-1a79-5a7a-8a43-541dfa6c60d6 |
| 2026-12-17T13:23:43.223037+00:00 | registry:review:operating | CASH | 100.0 | attestation-pay:3b089fdb-1a79-5a7a-8a43-541dfa6c60d6 |
| 2026-12-17T13:23:43.224058+00:00 | agency:guarantor:bond | CASH | -2400.0 | attestation-pay:6d8d6437-f85a-5f31-bf05-9cbb7973780e |
| 2026-12-17T13:23:43.224058+00:00 | user:creditor | CASH | 2400.0 | attestation-pay:6d8d6437-f85a-5f31-bf05-9cbb7973780e |
| 2026-12-17T13:23:44.746668+00:00 | user:b | CASH | -300.0 | attestation-pay:052f975b-631a-5610-b934-eec60cc42479 |
| 2026-12-17T13:23:44.746668+00:00 | attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow | CASH | 300.0 | attestation-pay:052f975b-631a-5610-b934-eec60cc42479 |
| 2026-12-17T13:23:44.810919+00:00 | user:b | CASH | -300.0 | attestation-pay:8b04992b-68d3-57ce-b490-98b8c46ff384 |
| 2026-12-17T13:23:44.810919+00:00 | attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow | CASH | 300.0 | attestation-pay:8b04992b-68d3-57ce-b490-98b8c46ff384 |
| 2026-12-17T13:23:45.405386+00:00 | attestation:case:d6afa98a-2a14-4cda-987f-a8f99a86dfe3:escrow | CASH | -100.0 | attestation-pay:6af1e282-ff51-586e-ac41-446bc5b58851 |
| 2026-12-17T13:23:45.405386+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:6af1e282-ff51-586e-ac41-446bc5b58851 |
| 2026-12-17T13:23:45.422973+00:00 | attestation:case:805f5d8d-dce2-48a9-a6ab-f77248da6d6e:escrow | CASH | -100.0 | attestation-pay:3378f87a-288f-5f5a-931d-eecabe51aaaf |
| 2026-12-17T13:23:45.422973+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:3378f87a-288f-5f5a-931d-eecabe51aaaf |
| 2026-12-17T13:23:45.435287+00:00 | attestation:case:b27933c0-f328-4ac0-8bd1-7b341beca1ea:escrow | CASH | -100.0 | attestation-pay:59717aa3-8a4b-5c6a-9b52-1e5e235d9bbe |
| 2026-12-17T13:23:45.435287+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:59717aa3-8a4b-5c6a-9b52-1e5e235d9bbe |
| 2026-12-17T13:23:45.477747+00:00 | attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow | CASH | -100.0 | attestation-pay:d801b592-61e0-54d3-8d1b-f08c28cb4cd9 |
| 2026-12-17T13:23:45.477747+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:d801b592-61e0-54d3-8d1b-f08c28cb4cd9 |
| 2026-12-17T13:23:45.484392+00:00 | attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow | CASH | -300.0 | attestation-pay:01d608c8-b6f7-5c74-b764-0d68c73e5101 |
| 2026-12-17T13:23:45.484392+00:00 | user:b | CASH | 300.0 | attestation-pay:01d608c8-b6f7-5c74-b764-0d68c73e5101 |
| 2026-12-17T13:23:45.485391+00:00 | agency:guarantor:bond | CASH | -100.0 | attestation-pay:d883db03-ac8f-538f-bf15-64ff18b4cf72 |
| 2026-12-17T13:23:45.485391+00:00 | registry:review:operating | CASH | 100.0 | attestation-pay:d883db03-ac8f-538f-bf15-64ff18b4cf72 |
| 2026-12-17T13:23:45.487391+00:00 | agency:guarantor:bond | CASH | -1900.0 | attestation-pay:aa3f737d-f521-5e3d-8b51-a346231cad7e |
| 2026-12-17T13:23:45.487391+00:00 | user:creditor | CASH | 1900.0 | attestation-pay:aa3f737d-f521-5e3d-8b51-a346231cad7e |
| 2026-12-17T13:23:45.535969+00:00 | attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow | CASH | -100.0 | attestation-pay:268ff359-70e1-586d-bcbf-ec974d39e809 |
| 2026-12-17T13:23:45.535969+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:268ff359-70e1-586d-bcbf-ec974d39e809 |
| 2026-12-17T13:23:45.538141+00:00 | attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow | CASH | -300.0 | attestation-pay:5c70020e-47a8-596a-bae8-6bef21fffbbf |
| 2026-12-17T13:23:45.538141+00:00 | user:b | CASH | 300.0 | attestation-pay:5c70020e-47a8-596a-bae8-6bef21fffbbf |
| 2026-12-17T13:23:45.539146+00:00 | agency:guarantor:bond | CASH | -100.0 | attestation-pay:38188206-330f-53e4-9998-69d9dc748b09 |
| 2026-12-17T13:23:45.539146+00:00 | registry:review:operating | CASH | 100.0 | attestation-pay:38188206-330f-53e4-9998-69d9dc748b09 |
| 2026-12-17T13:23:45.540654+00:00 | agency:guarantor:bond | CASH | -1900.0 | attestation-pay:9990adf9-8300-589d-b644-f69db26f6eb5 |
| 2026-12-17T13:23:45.540654+00:00 | user:creditor | CASH | 1900.0 | attestation-pay:9990adf9-8300-589d-b644-f69db26f6eb5 |
| 2026-12-17T13:23:46.773570+00:00 | user:b | CASH | -300.0 | attestation-pay:ed725696-7834-5992-92ba-fdced075c4da |
| 2026-12-17T13:23:46.773570+00:00 | attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow | CASH | 300.0 | attestation-pay:ed725696-7834-5992-92ba-fdced075c4da |
| 2026-12-17T13:23:47.616909+00:00 | attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow | CASH | -100.0 | attestation-pay:fdf96151-512b-51da-87c5-d0a9040484b3 |
| 2026-12-17T13:23:47.616909+00:00 | agency:guarantor:operating | CASH | 100.0 | attestation-pay:fdf96151-512b-51da-87c5-d0a9040484b3 |
| 2026-12-17T13:23:47.621960+00:00 | attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow | CASH | -300.0 | attestation-pay:25a6783e-f5a5-574e-9a1f-9f5f518005ba |
| 2026-12-17T13:23:47.621960+00:00 | user:b | CASH | 300.0 | attestation-pay:25a6783e-f5a5-574e-9a1f-9f5f518005ba |
| 2026-12-17T13:23:47.622958+00:00 | agency:guarantor:bond | CASH | -100.0 | attestation-pay:31f71791-66df-555c-82ea-6e14f127d8fa |
| 2026-12-17T13:23:47.622958+00:00 | registry:review:operating | CASH | 100.0 | attestation-pay:31f71791-66df-555c-82ea-6e14f127d8fa |
| 2026-12-17T13:23:47.623958+00:00 | agency:guarantor:bond | CASH | -2400.0 | attestation-pay:d0764628-231a-5435-bffb-8721c5d9550d |
| 2026-12-17T13:23:47.623958+00:00 | user:bank | CASH | 2400.0 | attestation-pay:d0764628-231a-5435-bffb-8721c5d9550d |

## 事件（真实 SQLite）

| 时间 | 类型 | 合约 | 载荷摘要 |
|---|---|---|---|
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_NPC", "service_id": "registry:default"} |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"kind": "DEFAULT_REVIEWER", "service_id": "registry:review"} |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "f6f21367-b0b3-485a-8d0d-c1a4742e126f", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "EARNINGS", "symbols": ["NEURALINK"], "tags": ["seed"], "truth_payload": {"... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "f6f21367-b0b3-485a-8d0d-c1a4742e126f", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "Neuralink 脑机接口三期临床实验数据远超预期... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "3c844e9a-c5ff-4bb1-813a-b6e13b49b0fa", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "MILITARY", "symbols": ["BLUEGOLD"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "3c844e9a-c5ff-4bb1-813a-b6e13b49b0fa", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "BlueGold 获得北方联盟 500 亿信用点防御... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "167d5659-ae78-43df-85ff-91a28794408e", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "ENERGY", "symbols": ["MARS_GEN"], "tags": ["seed"], "truth_payload": {"dec... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "167d5659-ae78-43df-85ff-91a28794408e", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "火星二号核聚变电站发生容器泄漏事故。", "vari... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "d8e71967-bc77-4142-a17f-1a897f31ad44", "created_at": "2026-12-17T09:00:00Z", "image_anchor_id": null, "image_uri": null, "kind": "FINANCE", "symbols": ["CIVILBANK"], "tags": ["seed"], "truth_payload": {"d... |
| 2026-12-17T09:00:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "system", "card_id": "d8e71967-bc77-4142-a17f-1a897f31ad44", "created_at": "2026-12-17T09:00:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "联邦储备局宣布将维持当前基准利率不变。", "var... |
| 2026-12-17T09:00:00+00:00 | attestation.service_registered |  | {"controller_id": "user:guarantor", "kind": "PLAYER", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 614655dd-4dbc-4791-a100-1ad917e185ce | {"contract_id": "614655dd-4dbc-4791-a100-1ad917e185ce", "created_at": "2026-12-17T09:00:00Z", "kind": "SERVICE", "parties": ["user:guarantor", "agency:guarantor:bond"], "required_signers": ["user:guarantor"], "terms":... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 614655dd-4dbc-4791-a100-1ad917e185ce | {"contract_id": "614655dd-4dbc-4791-a100-1ad917e185ce", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:guarantor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 614655dd-4dbc-4791-a100-1ad917e185ce | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "614655dd-4dbc-4791-a100-1ad917e185ce"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SETTLED | 614655dd-4dbc-4791-a100-1ad917e185ce | {"completes_contract": true, "contract_id": "614655dd-4dbc-4791-a100-1ad917e185ce", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:00:00Z", "settlement_event_id": "42f806e9-14a0-40c5-9eaf-44d45f... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 7587d35a-5595-4f06-8619-d6085c6217c2 | {"contract_id": "7587d35a-5595-4f06-8619-d6085c6217c2", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:creditor", "user:borrower_a"], "required_signers": ["user:creditor", "user:borrower_a"],... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 7587d35a-5595-4f06-8619-d6085c6217c2 | {"contract_id": "7587d35a-5595-4f06-8619-d6085c6217c2", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 7587d35a-5595-4f06-8619-d6085c6217c2 | {"contract_id": "7587d35a-5595-4f06-8619-d6085c6217c2", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:borrower_a"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 7587d35a-5595-4f06-8619-d6085c6217c2 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "7587d35a-5595-4f06-8619-d6085c6217c2"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 734dd4ed-6c2d-40ca-87a2-05a151e810ce | {"contract_id": "734dd4ed-6c2d-40ca-87a2-05a151e810ce", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:creditor", "user:borrower_a"], "required_signers": ["user:creditor", "user:borrower_a"],... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 734dd4ed-6c2d-40ca-87a2-05a151e810ce | {"contract_id": "734dd4ed-6c2d-40ca-87a2-05a151e810ce", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 734dd4ed-6c2d-40ca-87a2-05a151e810ce | {"contract_id": "734dd4ed-6c2d-40ca-87a2-05a151e810ce", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:borrower_a"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 734dd4ed-6c2d-40ca-87a2-05a151e810ce | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "734dd4ed-6c2d-40ca-87a2-05a151e810ce"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06 | {"contract_id": "ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:creditor", "user:borrower_b"], "required_signers": ["user:creditor", "user:borrower_b"],... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06 | {"contract_id": "ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06 | {"contract_id": "ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:borrower_b"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:creditor", "user:borrower_c"], "required_signers": ["user:creditor", "user:borrower_c"],... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:borrower_c"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:creditor", "user:borrower_d"], "required_signers": ["user:creditor", "user:borrower_d"],... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:borrower_d"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_CREATED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"contract_id": "9546ef87-d1b5-48dc-9701-02d378817711", "created_at": "2026-12-17T09:00:00Z", "kind": "RULES", "parties": ["user:creditor", "user:borrower_d"], "required_signers": ["user:creditor", "user:borrower_d"],... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"contract_id": "9546ef87-d1b5-48dc-9701-02d378817711", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_SIGNED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"contract_id": "9546ef87-d1b5-48dc-9701-02d378817711", "signed_at": "2026-12-17T09:00:00Z", "signer": "user:borrower_d"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_ACTIVATED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"activated_at": "2026-12-17T09:00:00Z", "contract_id": "9546ef87-d1b5-48dc-9701-02d378817711"} |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 734dd4ed-6c2d-40ca-87a2-05a151e810ce | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "734dd4ed-6c2d-40ca-87a2-05a151e810ce", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:00:00Z", "reason": null, ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 7587d35a-5595-4f06-8619-d6085c6217c2 | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "7587d35a-5595-4f06-8619-d6085c6217c2", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:00:00Z", "reason": null, ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "9546ef87-d1b5-48dc-9701-02d378817711", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:00:00Z", "reason": null, ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:00:00Z", "reason": null, ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06 | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:00:00Z", "reason": null, ... |
| 2026-12-17T09:00:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:00:00Z", "reason": null, ... |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:creditor", "mode": "NO_OBJECTION", "object_ref": "contract:7587d35a-5595-4f06-8619-d6085c6217c2", "quote_id": "ae93d7a1-15a8-45d8-b4c2-22607d75616d", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 100.0, "guarantee_limit": 2000.0, "quote_id": "ae93d7a1-15a8-45d8-b4c2-22607d75616d", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "d6afa98a-2a14-4cda-987f-a8f99a86dfe3", "challenge_id": null, "from_account": "user:creditor", "kind": "FEE_ESCROW", "payment_key": "case:d6afa98a-2a14-4cda-987f-a8f99a86dfe3:fee_escrow", ... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "d6afa98a-2a14-4cda-987f-a8f99a86dfe3", "challenge_deadline": "2026-12-17T10:29:00+00:00", "client_id": "user:creditor", "close_at": "2026-12-17T10:29:00+00:00", "fee": 100.0, "fee_payer": "user:creditor",... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 2000.0, "bond_account": "agency:guarantor:bond", "case_id": "d6afa98a-2a14-4cda-987f-a8f99a86dfe3", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:creditor", "mode": "NO_OBJECTION", "object_ref": "contract:734dd4ed-6c2d-40ca-87a2-05a151e810ce", "quote_id": "6e2a6e2a-d495-47e2-80ce-a5a419491339", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 100.0, "guarantee_limit": 2000.0, "quote_id": "6e2a6e2a-d495-47e2-80ce-a5a419491339", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "805f5d8d-dce2-48a9-a6ab-f77248da6d6e", "challenge_id": null, "from_account": "user:creditor", "kind": "FEE_ESCROW", "payment_key": "case:805f5d8d-dce2-48a9-a6ab-f77248da6d6e:fee_escrow", ... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "805f5d8d-dce2-48a9-a6ab-f77248da6d6e", "challenge_deadline": "2026-12-17T10:29:00+00:00", "client_id": "user:creditor", "close_at": "2026-12-17T10:29:00+00:00", "fee": 100.0, "fee_payer": "user:creditor",... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 2000.0, "bond_account": "agency:guarantor:bond", "case_id": "805f5d8d-dce2-48a9-a6ab-f77248da6d6e", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:creditor", "mode": "NO_OBJECTION", "object_ref": "contract:ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06", "quote_id": "114d8436-b1da-4487-ac0e-492a31703440", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 100.0, "guarantee_limit": 2000.0, "quote_id": "114d8436-b1da-4487-ac0e-492a31703440", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "b27933c0-f328-4ac0-8bd1-7b341beca1ea", "challenge_id": null, "from_account": "user:creditor", "kind": "FEE_ESCROW", "payment_key": "case:b27933c0-f328-4ac0-8bd1-7b341beca1ea:fee_escrow", ... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "b27933c0-f328-4ac0-8bd1-7b341beca1ea", "challenge_deadline": "2026-12-17T10:29:00+00:00", "client_id": "user:creditor", "close_at": "2026-12-17T10:29:00+00:00", "fee": 100.0, "fee_payer": "user:creditor",... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 2000.0, "bond_account": "agency:guarantor:bond", "case_id": "b27933c0-f328-4ac0-8bd1-7b341beca1ea", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:creditor", "mode": "EXCEPTION", "object_ref": "contract:e1ea5076-9933-4b8a-a3ea-2049369d700e", "quote_id": "d584878f-0815-4c98-9663-a82bd4e94853", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 100.0, "guarantee_limit": 2500.0, "quote_id": "d584878f-0815-4c98-9663-a82bd4e94853", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": null, "from_account": "user:creditor", "kind": "FEE_ESCROW", "payment_key": "case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:fee_escrow", ... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_deadline": null, "client_id": "user:creditor", "close_at": "2026-12-17T10:29:00+00:00", "fee": 100.0, "fee_payer": "user:creditor", "guarantee_limit": 250... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 2500.0, "bond_account": "agency:guarantor:bond", "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:creditor", "mode": "NO_OBJECTION", "object_ref": "contract:fbe0359c-a477-4b26-9e56-8ca501c67e5f", "quote_id": "5a80b660-69db-471d-9dae-0242907df707", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 100.0, "guarantee_limit": 2000.0, "quote_id": "5a80b660-69db-471d-9dae-0242907df707", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": null, "from_account": "user:creditor", "kind": "FEE_ESCROW", "payment_key": "case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:fee_escrow", ... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_deadline": "2026-12-17T10:29:00+00:00", "client_id": "user:creditor", "close_at": "2026-12-17T10:29:00+00:00", "fee": 100.0, "fee_payer": "user:creditor",... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 2000.0, "bond_account": "agency:guarantor:bond", "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_requested |  | {"client_id": "user:creditor", "mode": "NO_OBJECTION", "object_ref": "contract:9546ef87-d1b5-48dc-9701-02d378817711", "quote_id": "9c069a6d-c926-4fbd-9253-ad2747f03316", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.quote_offered |  | {"degraded": false, "expires_at": "2026-12-17T10:00:00+00:00", "fee": 100.0, "guarantee_limit": 2000.0, "quote_id": "9c069a6d-c926-4fbd-9253-ad2747f03316", "service_id": "agency:guarantor"} |
| 2026-12-17T09:00:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": null, "from_account": "user:creditor", "kind": "FEE_ESCROW", "payment_key": "case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:fee_escrow", ... |
| 2026-12-17T09:00:00+00:00 | attestation.case_opened |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_deadline": "2026-12-17T10:29:00+00:00", "client_id": "user:creditor", "close_at": "2026-12-17T10:29:00+00:00", "fee": 100.0, "fee_payer": "user:creditor",... |
| 2026-12-17T09:00:00+00:00 | attestation.bond_reserved |  | {"amount": 2000.0, "bond_account": "agency:guarantor:bond", "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "service_id": "agency:guarantor"} |
| 2026-12-17T09:04:00+00:00 | attestation.material_submitted |  | {"case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "digest": "929458b97f52e76aac19e0701c8504206c356f3a220932c0e926c3f4039bbc3b", "material_id": "0f34df36-a83c-4854-856b-40e79f56feb3", "replaces_material_id": null, "s... |
| 2026-12-17T09:04:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": null, "from_account": "attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow", "kind": "FEE_RELEASE", "payment_key": "case:da... |
| 2026-12-17T09:04:00+00:00 | attestation.claim_issued |  | {"basis": {"action": "EXCEPTION", "adapter_id": "offline:deterministic", "basis": "material_review", "caveat": "deterministic offline review limited to authorised materials and the accepted proposition scope", "confli... |
| 2026-12-17T09:05:00+00:00 | EventType.CONTRACT_CREATED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f", "created_at": "2026-12-17T09:05:00Z", "kind": "RULES", "parties": ["user:bank", "user:enterprise"], "required_signers": ["user:bank", "user:enterprise"], "terms"... |
| 2026-12-17T09:05:00+00:00 | attestation.quote_requested |  | {"client_id": "user:bank", "mode": "NO_OBJECTION", "object_ref": "contract:1fe68c07-f7a1-480b-8b88-550fbff8e65f", "quote_id": "68c3ee35-b7af-447d-976d-762d7bd16afe", "service_id": "agency:guarantor"} |
| 2026-12-17T09:05:00+00:00 | attestation.quote_requested |  | {"client_id": "user:bank", "mode": "NO_OBJECTION", "object_ref": "contract:1fe68c07-f7a1-480b-8b88-550fbff8e65f", "quote_id": "e0d01b88-94f0-4693-b593-34bba0f90225", "service_id": "agency:guarantor"} |
| 2026-12-17T09:05:00+00:00 | attestation.quote_offered |  | {"degraded": true, "expires_at": "2026-12-17T10:05:00+00:00", "fee": 100.0, "guarantee_limit": 2500.0, "quote_id": "e0d01b88-94f0-4693-b593-34bba0f90225", "service_id": "agency:guarantor"} |
| 2026-12-17T09:05:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": null, "from_account": "user:bank", "kind": "FEE_ESCROW", "payment_key": "case:d60889b8-175b-4704-b4c3-934810f1772d:fee_escrow", "to_... |
| 2026-12-17T09:05:00+00:00 | attestation.case_opened |  | {"case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_deadline": "2026-12-17T11:39:00+00:00", "client_id": "user:bank", "close_at": "2026-12-17T11:39:00+00:00", "fee": 100.0, "fee_payer": "user:bank", "guaran... |
| 2026-12-17T09:05:00+00:00 | attestation.bond_reserved |  | {"amount": 2500.0, "bond_account": "agency:guarantor:bond", "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "service_id": "agency:guarantor"} |
| 2026-12-17T09:07:00+00:00 | EventType.CONTRACT_SIGNED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f", "signed_at": "2026-12-17T09:07:00Z", "signer": "user:bank"} |
| 2026-12-17T09:07:00+00:00 | EventType.CONTRACT_SIGNED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f", "signed_at": "2026-12-17T09:07:00Z", "signer": "user:enterprise"} |
| 2026-12-17T09:07:00+00:00 | EventType.CONTRACT_ACTIVATED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"activated_at": "2026-12-17T09:07:00Z", "contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f"} |
| 2026-12-17T09:07:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:07:00Z", "reason": null, ... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_CREATED | a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f | {"contract_id": "a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f", "created_at": "2026-12-17T09:12:00Z", "kind": "SERVICE", "parties": ["user:borrower_c", "user:supplier"], "required_signers": ["user:borrower_c", "user:supplier"... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f | {"contract_id": "a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:borrower_c"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f | {"contract_id": "a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:supplier"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_ACTIVATED | a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f | {"activated_at": "2026-12-17T09:12:00Z", "contract_id": "a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SETTLED | a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f | {"completes_contract": true, "contract_id": "a34cc407-5f77-4449-9e1b-dbb6fa9b5a7f", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:12:00Z", "settlement_event_id": "32ec3624-1386-4a81-b883-48d18b... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_CREATED | 037a4f33-0f50-4328-9980-ab48034f799c | {"contract_id": "037a4f33-0f50-4328-9980-ab48034f799c", "created_at": "2026-12-17T09:12:00Z", "kind": "SERVICE", "parties": ["user:borrower_d", "user:supplier"], "required_signers": ["user:borrower_d", "user:supplier"... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | 037a4f33-0f50-4328-9980-ab48034f799c | {"contract_id": "037a4f33-0f50-4328-9980-ab48034f799c", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:borrower_d"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | 037a4f33-0f50-4328-9980-ab48034f799c | {"contract_id": "037a4f33-0f50-4328-9980-ab48034f799c", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:supplier"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_ACTIVATED | 037a4f33-0f50-4328-9980-ab48034f799c | {"activated_at": "2026-12-17T09:12:00Z", "contract_id": "037a4f33-0f50-4328-9980-ab48034f799c"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SETTLED | 037a4f33-0f50-4328-9980-ab48034f799c | {"completes_contract": true, "contract_id": "037a4f33-0f50-4328-9980-ab48034f799c", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:12:00Z", "settlement_event_id": "731f25c8-3e58-447a-9ede-3019b0... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_CREATED | 3f4a430e-b90a-483c-b36b-bba45c6d7f86 | {"contract_id": "3f4a430e-b90a-483c-b36b-bba45c6d7f86", "created_at": "2026-12-17T09:12:00Z", "kind": "SERVICE", "parties": ["user:enterprise", "user:supplier"], "required_signers": ["user:enterprise", "user:supplier"... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | 3f4a430e-b90a-483c-b36b-bba45c6d7f86 | {"contract_id": "3f4a430e-b90a-483c-b36b-bba45c6d7f86", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:enterprise"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | 3f4a430e-b90a-483c-b36b-bba45c6d7f86 | {"contract_id": "3f4a430e-b90a-483c-b36b-bba45c6d7f86", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:supplier"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_ACTIVATED | 3f4a430e-b90a-483c-b36b-bba45c6d7f86 | {"activated_at": "2026-12-17T09:12:00Z", "contract_id": "3f4a430e-b90a-483c-b36b-bba45c6d7f86"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SETTLED | 3f4a430e-b90a-483c-b36b-bba45c6d7f86 | {"completes_contract": true, "contract_id": "3f4a430e-b90a-483c-b36b-bba45c6d7f86", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:12:00Z", "settlement_event_id": "b665f544-131e-4dcf-8315-6d32d8... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_CREATED | ee291920-b5dd-4eb7-8c06-20be402878d2 | {"contract_id": "ee291920-b5dd-4eb7-8c06-20be402878d2", "created_at": "2026-12-17T09:12:00Z", "kind": "SERVICE", "parties": ["user:creditor", "user:b"], "required_signers": ["user:creditor", "user:b"], "terms": {"note... |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | ee291920-b5dd-4eb7-8c06-20be402878d2 | {"contract_id": "ee291920-b5dd-4eb7-8c06-20be402878d2", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:creditor"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SIGNED | ee291920-b5dd-4eb7-8c06-20be402878d2 | {"contract_id": "ee291920-b5dd-4eb7-8c06-20be402878d2", "signed_at": "2026-12-17T09:12:00Z", "signer": "user:b"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_ACTIVATED | ee291920-b5dd-4eb7-8c06-20be402878d2 | {"activated_at": "2026-12-17T09:12:00Z", "contract_id": "ee291920-b5dd-4eb7-8c06-20be402878d2"} |
| 2026-12-17T09:12:00+00:00 | EventType.CONTRACT_SETTLED | ee291920-b5dd-4eb7-8c06-20be402878d2 | {"completes_contract": true, "contract_id": "ee291920-b5dd-4eb7-8c06-20be402878d2", "runs_after": null, "runs_before": null, "settled_at": "2026-12-17T09:12:00Z", "settlement_event_id": "42e580fd-7a57-4155-945c-9d7fe0... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 734dd4ed-6c2d-40ca-87a2-05a151e810ce | {"completes_contract": true, "condition_evidence": {"result": true}, "contract_id": "734dd4ed-6c2d-40ca-87a2-05a151e810ce", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:15:00Z", "reason": null, "... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 7587d35a-5595-4f06-8619-d6085c6217c2 | {"completes_contract": true, "condition_evidence": {"result": true}, "contract_id": "7587d35a-5595-4f06-8619-d6085c6217c2", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:15:00Z", "reason": null, "... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "9546ef87-d1b5-48dc-9701-02d378817711", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:15:00Z", "reason": null, ... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_DEFAULTED | 9546ef87-d1b5-48dc-9701-02d378817711 | {"completes_contract": null, "contract_id": "9546ef87-d1b5-48dc-9701-02d378817711", "defaulted_at": "2026-12-17T09:15:00Z", "fill_ratio": 0.0, "runs_after": null, "runs_before": null, "settlement_event_id": "b99eb639-... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:15:00Z", "reason": null, ... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_DEFAULTED | e1ea5076-9933-4b8a-a3ea-2049369d700e | {"completes_contract": null, "contract_id": "e1ea5076-9933-4b8a-a3ea-2049369d700e", "defaulted_at": "2026-12-17T09:15:00Z", "fill_ratio": 0.0, "runs_after": null, "runs_before": null, "settlement_event_id": "bea6b954-... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06 | {"completes_contract": true, "condition_evidence": {"result": true}, "contract_id": "ef1a5b12-ddf8-4fb5-801c-8b6c5cfdad06", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:15:00Z", "reason": null, "... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f", "evaluated": true, "executed": true, "executed_at": "2026-12-17T09:15:00Z", "reason": null, ... |
| 2026-12-17T09:15:00+00:00 | EventType.CONTRACT_DEFAULTED | fbe0359c-a477-4b26-9e56-8ca501c67e5f | {"completes_contract": null, "contract_id": "fbe0359c-a477-4b26-9e56-8ca501c67e5f", "defaulted_at": "2026-12-17T09:15:00Z", "fill_ratio": 0.0, "runs_after": null, "runs_before": null, "settlement_event_id": "0bc32cb5-... |
| 2026-12-17T09:16:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": "c46d096a-e685-4333-92f8-7b021dcc9782", "from_account": "user:creditor", "kind": "CHALLENGE_DEPOSIT", "payment_key": "challenge:c46d... |
| 2026-12-17T09:16:00+00:00 | attestation.challenge_submitted |  | {"appeal_of": null, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": "c46d096a-e685-4333-92f8-7b021dcc9782", "claim_id": "1da49287-2a35-4dcb-b3be-2d3ae4d9604a", "deposit_amount": 300.0, "late_evidenc... |
| 2026-12-17T09:16:00+00:00 | attestation.claim_corrected |  | {"basis": {"adapter_id": "offline:deterministic", "basis": "independent_review", "caveat": "independent review limited to materials authorised to the reviewer under the accepted proposition", "conflict": false, "mater... |
| 2026-12-17T09:16:00+00:00 | attestation.challenge_ruled |  | {"appeal_deadline": null, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": "c46d096a-e685-4333-92f8-7b021dcc9782", "conclusion": "FOUND", "final": true, "new_claim_id": "52eb9013-9465-422f-b033-45cbc... |
| 2026-12-17T09:16:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": "c46d096a-e685-4333-92f8-7b021dcc9782", "from_account": "attestation:case:dab56bc1-2076-4d6d-ab2c-6b08ec6216fa:escrow", "kind": "DEP... |
| 2026-12-17T09:16:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": "c46d096a-e685-4333-92f8-7b021dcc9782", "from_account": "agency:guarantor:bond", "kind": "REVIEW_FEE", "payment_key": "challenge:c46... |
| 2026-12-17T09:16:00+00:00 | attestation.payment |  | {"amount": 2400.0, "case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "challenge_id": "c46d096a-e685-4333-92f8-7b021dcc9782", "from_account": "agency:guarantor:bond", "kind": "GUARANTEE_PAYOUT", "payment_key": "challe... |
| 2026-12-17T09:17:00+00:00 | attestation.material_submitted |  | {"case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "digest": "a052500330cb58e94b2302c551aef12876587b04969d31eafd69df5ddade04ca", "material_id": "a3e2e7bd-b4b3-426b-aad9-a546f86a3bed", "replaces_material_id": null, "s... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "e7e2d625-669a-40d8-867c-3454859d84ca", "created_at": "2026-12-17T09:22:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["ENT"], "tags": ["guarantee", "seventh"], "truth_payloa... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant", "card_id": "e7e2d625-669a-40d8-867c-3454859d84ca", "created_at": "2026-12-17T09:22:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "线报：部分担保贷款到期未还，借款方已... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:reporter", "card_id": "e7e2d625-669a-40d8-867c-3454859d84ca", "created_at": "2026-12-17T09:22:00Z", "influence_cost": 0.0, "parent_variant_id": "ea402c79-e055-45b9-9b8f-5c6c465c0efa", "risk_roll": ... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e7e2d625-669a-40d8-867c-3454859d84ca", "delivered_at": "2026-12-17T09:22:00Z", "delivery_id": "95bdec0f-94ff-43b0-b5a8-bb87ee20f4eb", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:informant",... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "e7e2d625-669a-40d8-867c-3454859d84ca", "delivered_at": "2026-12-17T09:22:00Z", "delivery_id": "43d3f36d-da1b-4b72-951e-a25b73784665", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:reporter", ... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "f7e45108-2dae-4f6b-97b1-114031a67600", "created_at": "2026-12-17T09:22:00Z", "image_anchor_id": null, "image_uri": null, "kind": "LEAK", "symbols": ["ENT"], "tags": ["guarantee"], "truth_payload": {"insid... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:informant2", "card_id": "f7e45108-2dae-4f6b-97b1-114031a67600", "created_at": "2026-12-17T09:22:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "独立线索：借款方把贷款资金支付给供... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_DELIVERED |  | {"card_id": "f7e45108-2dae-4f6b-97b1-114031a67600", "delivered_at": "2026-12-17T09:22:00Z", "delivery_id": "e80497d4-0b83-4d69-bede-037d150151b5", "delivery_reason": "PRIVATE_BRIEF", "from_actor_id": "user:informant2"... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "b6174239-f4f0-412a-aa7c-fb3a77b6b85c", "created_at": "2026-12-17T09:22:00Z", "image_anchor_id": null, "image_uri": null, "kind": "RUMOR", "symbols": ["ENT"], "tags": ["investigation", "enterprise"], "trut... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:b", "card_id": "b6174239-f4f0-412a-aa7c-fb3a77b6b85c", "created_at": "2026-12-17T09:22:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "第七笔借款企业将贷款资金转付关联供应商，到期还款账户... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_OWNERSHIP_GRANTED |  | {"card_id": "b6174239-f4f0-412a-aa7c-fb3a77b6b85c", "granted_at": "2026-12-17T09:22:00Z", "granter_id": "user:b", "to_user_id": "user:b"} |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "99a1ff2a-dc38-4e5e-9a92-fefa6e378870", "created_at": "2026-12-17T09:22:00Z", "image_anchor_id": null, "image_uri": null, "kind": "RUMOR", "symbols": ["ENT"], "tags": ["investigation", "public-brief"], "tr... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:b", "card_id": "99a1ff2a-dc38-4e5e-9a92-fefa6e378870", "created_at": "2026-12-17T09:22:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "调查简报：部分担保项目出现还款异常；公开的无违约记录... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_OWNERSHIP_GRANTED |  | {"card_id": "99a1ff2a-dc38-4e5e-9a92-fefa6e378870", "granted_at": "2026-12-17T09:22:00Z", "granter_id": "user:b", "to_user_id": "user:b"} |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_CARD_CREATED |  | {"card_id": "575f3411-3c97-4bab-8ce2-474abfe04714", "created_at": "2026-12-17T09:22:00Z", "image_anchor_id": null, "image_uri": null, "kind": "RUMOR", "symbols": ["ENT"], "tags": ["investigation", "unrelated"], "truth... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_VARIANT_EMITTED |  | {"author_id": "user:b", "card_id": "575f3411-3c97-4bab-8ce2-474abfe04714", "created_at": "2026-12-17T09:22:00Z", "influence_cost": 0.0, "parent_variant_id": null, "risk_roll": null, "text": "无关案件简报：另一宗泊位租赁争议的内部记录（与本次披... |
| 2026-12-17T09:22:00+00:00 | EventType.NEWS_OWNERSHIP_GRANTED |  | {"card_id": "575f3411-3c97-4bab-8ce2-474abfe04714", "granted_at": "2026-12-17T09:22:00Z", "granter_id": "user:b", "to_user_id": "user:b"} |
| 2026-12-17T13:23:44.555676+00:00 | EventType.CHAT_THREAD_OPENED |  | {"opened_at": "2026-12-17T13:23:44.554676Z", "participant_a": "user:b", "participant_b": "user:informant", "thread_id": "pm:user:b\|user:informant"} |
| 2026-12-17T13:23:44.567879+00:00 | EventType.CHAT_MESSAGE_SENT |  | {"content": "内部确认：相关资金已转出，借款方到期无法还款。", "message_id": "611a4306-e8ff-4d6b-b8d2-62d95ecf277c", "message_type": "TEXT", "payload": {"anonymous": false, "mentions_contracts": [], "mentions_players": [], "sender_caste": "U... |
| 2026-12-17T13:23:44.583441+00:00 | EventType.CHAT_THREAD_OPENED |  | {"opened_at": "2026-12-17T13:23:44.583441Z", "participant_a": "user:b", "participant_b": "user:borrower_d", "thread_id": "pm:user:b\|user:borrower_d"} |
| 2026-12-17T13:23:44.592960+00:00 | EventType.CHAT_MESSAGE_SENT |  | {"content": "本公司已按期足额偿还全部担保贷款，不存在任何违约。", "message_id": "649df4cc-85d8-41e5-a61a-a5aac9feb2f6", "message_type": "TEXT", "payload": {"anonymous": false, "mentions_contracts": [], "mentions_players": [], "sender_caste": ... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "6e4fc621cb9813586bc5ce778aa514aba8abeadba832373b0be8dc2b31f8cf84", "material_id": "93cef422-bc99-4502-af6f-f5dd5df5dd09", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "3b7eeca89ff1f6321ae112651b014ac26000b03ae0863fe207b8b12ee4e0066c", "material_id": "a243dab1-529a-4556-90bc-f73d358f9733", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "d44f51f0a3939278f14c4c6f6ab5058e74fb4e9319343989fe7454a7c395a8ba", "material_id": "bac2218f-92d4-46b8-bd5e-2f9cc7a3e709", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "d4af2c2dbcbaa03c0c296bd082a2882d2b4d67bb340199ba4b1b427cca806f1a", "material_id": "38263727-6c43-40c2-9332-e73313ad62a6", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "a77ab218c0379ea27522cedeebd16d245f567ed7432834447a3f83c4187c22c9", "material_id": "58cf5c19-1c8b-4cbe-9649-0944a860e75e", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "825ad395e53d56ddf96667c6279140768d9e82631b6a729266d8f9269013248b", "material_id": "d515c703-5e90-4bfb-b0e8-dc0bffeaa580", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "f59a4770ff350b14c01d3d7554a8337b3a3db4775e58e5549617b3861b90f5a8", "material_id": "5925a5c3-23ae-4960-a4af-bcdc13c31275", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "1ef3031b1e19ee94d6d14181cbb287c1f9846da39d3439cb6fb90ed8f08e675d", "material_id": "fbef5723-23e7-45cf-952c-1918c3cff0c8", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "digest": "6fcc17a94a8596d606ea9c51a3513bcc795449fdabdac943616284a586a72d1e", "material_id": "8103a631-fad8-4073-a28c-d272bcaf03cd", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": "574c2471-0cb1-44bd-b21d-0e696fa668de", "from_account": "user:b", "kind": "CHALLENGE_DEPOSIT", "payment_key": "challenge:574c2471-0c... |
| 2026-12-17T09:35:00+00:00 | attestation.challenge_submitted |  | {"appeal_of": null, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": "574c2471-0cb1-44bd-b21d-0e696fa668de", "claim_id": null, "deposit_amount": 300.0, "late_evidence": false, "materials": ["a42c57d6... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "6e4fc621cb9813586bc5ce778aa514aba8abeadba832373b0be8dc2b31f8cf84", "material_id": "0f7351ec-3bd9-4849-991d-8976e4185bce", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "3b7eeca89ff1f6321ae112651b014ac26000b03ae0863fe207b8b12ee4e0066c", "material_id": "41b000c5-94d9-4cfb-8131-859ec5dc7ce1", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "d44f51f0a3939278f14c4c6f6ab5058e74fb4e9319343989fe7454a7c395a8ba", "material_id": "09b43959-5299-490d-ad47-ccc4d58a1d5b", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "d4af2c2dbcbaa03c0c296bd082a2882d2b4d67bb340199ba4b1b427cca806f1a", "material_id": "3bcb258d-e114-4934-aa31-806edfffa023", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "a77ab218c0379ea27522cedeebd16d245f567ed7432834447a3f83c4187c22c9", "material_id": "cf964234-8ec5-4503-9671-cc37d3998d0b", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "825ad395e53d56ddf96667c6279140768d9e82631b6a729266d8f9269013248b", "material_id": "f21e0eea-b425-48ca-aaa1-5fd2d1e679c6", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "f59a4770ff350b14c01d3d7554a8337b3a3db4775e58e5549617b3861b90f5a8", "material_id": "45afe32d-e0ff-43fc-a3fb-7fd6d245c833", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "9508ba2475956cc7be78edcdcf65d45c185f3fe02ae68365eabbe0012258fa23", "material_id": "c123a74a-5bad-4861-9c13-f19ae134802a", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.material_submitted |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "digest": "27d719d6e9e0a45fe9c7b9fe5da82e248ef18f96e48d49500959072b2dc603fd", "material_id": "4ea8b584-620d-4fae-a0d0-a9bf4211a40e", "replaces_material_id": null, "s... |
| 2026-12-17T09:35:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": "3d82f41b-e313-477a-ab29-b28affc90da4", "from_account": "user:b", "kind": "CHALLENGE_DEPOSIT", "payment_key": "challenge:3d82f41b-e3... |
| 2026-12-17T09:35:00+00:00 | attestation.challenge_submitted |  | {"appeal_of": null, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": "3d82f41b-e313-477a-ab29-b28affc90da4", "claim_id": null, "deposit_amount": 300.0, "late_evidence": false, "materials": ["0f80fb15... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "d6afa98a-2a14-4cda-987f-a8f99a86dfe3", "challenge_id": null, "from_account": "attestation:case:d6afa98a-2a14-4cda-987f-a8f99a86dfe3:escrow", "kind": "FEE_RELEASE", "payment_key": "case:d6... |
| 2026-12-17T10:30:00+00:00 | attestation.claim_issued |  | {"basis": {"basis": "no_valid_challenge_by_deadline", "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed", "challenge_deadline": "2026-12-17T10:29:00+00:00", "challenge_window_... |
| 2026-12-17T10:30:00+00:00 | attestation.case_closed |  | {"case_id": "d6afa98a-2a14-4cda-987f-a8f99a86dfe3", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "805f5d8d-dce2-48a9-a6ab-f77248da6d6e", "challenge_id": null, "from_account": "attestation:case:805f5d8d-dce2-48a9-a6ab-f77248da6d6e:escrow", "kind": "FEE_RELEASE", "payment_key": "case:80... |
| 2026-12-17T10:30:00+00:00 | attestation.claim_issued |  | {"basis": {"basis": "no_valid_challenge_by_deadline", "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed", "challenge_deadline": "2026-12-17T10:29:00+00:00", "challenge_window_... |
| 2026-12-17T10:30:00+00:00 | attestation.case_closed |  | {"case_id": "805f5d8d-dce2-48a9-a6ab-f77248da6d6e", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "b27933c0-f328-4ac0-8bd1-7b341beca1ea", "challenge_id": null, "from_account": "attestation:case:b27933c0-f328-4ac0-8bd1-7b341beca1ea:escrow", "kind": "FEE_RELEASE", "payment_key": "case:b2... |
| 2026-12-17T10:30:00+00:00 | attestation.claim_issued |  | {"basis": {"basis": "no_valid_challenge_by_deadline", "caveat": "procedural no-objection pass; no investigation was conducted and none is claimed", "challenge_deadline": "2026-12-17T10:29:00+00:00", "challenge_window_... |
| 2026-12-17T10:30:00+00:00 | attestation.case_closed |  | {"case_id": "b27933c0-f328-4ac0-8bd1-7b341beca1ea", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T10:30:00+00:00 | attestation.case_closed |  | {"case_id": "dab56bc1-2076-4d6d-ab2c-6b08ec6216fa", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": null, "from_account": "attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow", "kind": "FEE_RELEASE", "payment_key": "case:ab... |
| 2026-12-17T10:30:00+00:00 | attestation.claim_issued |  | {"basis": {"adapter_id": "offline:deterministic", "basis": "independent_review", "caveat": "independent review limited to materials authorised to the reviewer under the accepted proposition", "conflict": false, "mater... |
| 2026-12-17T10:30:00+00:00 | attestation.challenge_ruled |  | {"appeal_deadline": null, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": "574c2471-0cb1-44bd-b21d-0e696fa668de", "conclusion": "FOUND", "final": true, "new_claim_id": "bb038cc4-245a-4b9e-b06d-84022... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": "574c2471-0cb1-44bd-b21d-0e696fa668de", "from_account": "attestation:case:ab6ee929-d566-449a-83cd-3ee8ed12a8c5:escrow", "kind": "DEP... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": "574c2471-0cb1-44bd-b21d-0e696fa668de", "from_account": "agency:guarantor:bond", "kind": "REVIEW_FEE", "payment_key": "challenge:574... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 1900.0, "case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "challenge_id": "574c2471-0cb1-44bd-b21d-0e696fa668de", "from_account": "agency:guarantor:bond", "kind": "GUARANTEE_PAYOUT", "payment_key": "challe... |
| 2026-12-17T10:30:00+00:00 | attestation.case_closed |  | {"case_id": "ab6ee929-d566-449a-83cd-3ee8ed12a8c5", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": null, "from_account": "attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow", "kind": "FEE_RELEASE", "payment_key": "case:2f... |
| 2026-12-17T10:30:00+00:00 | attestation.claim_issued |  | {"basis": {"adapter_id": "offline:deterministic", "basis": "independent_review", "caveat": "independent review limited to materials authorised to the reviewer under the accepted proposition", "conflict": false, "mater... |
| 2026-12-17T10:30:00+00:00 | attestation.challenge_ruled |  | {"appeal_deadline": null, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": "3d82f41b-e313-477a-ab29-b28affc90da4", "conclusion": "FOUND", "final": true, "new_claim_id": "87889cdc-fc83-47ba-8c08-5763b... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": "3d82f41b-e313-477a-ab29-b28affc90da4", "from_account": "attestation:case:2f04c78b-facc-4b42-b4ec-3b5c972d1554:escrow", "kind": "DEP... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": "3d82f41b-e313-477a-ab29-b28affc90da4", "from_account": "agency:guarantor:bond", "kind": "REVIEW_FEE", "payment_key": "challenge:3d8... |
| 2026-12-17T10:30:00+00:00 | attestation.payment |  | {"amount": 1900.0, "case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "challenge_id": "3d82f41b-e313-477a-ab29-b28affc90da4", "from_account": "agency:guarantor:bond", "kind": "GUARANTEE_PAYOUT", "payment_key": "challe... |
| 2026-12-17T10:30:00+00:00 | attestation.case_closed |  | {"case_id": "2f04c78b-facc-4b42-b4ec-3b5c972d1554", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T10:37:00+00:00 | EventType.CONTRACT_RULE_EXECUTED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"completes_contract": false, "condition_evidence": {"result": true}, "contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f", "evaluated": true, "executed": true, "executed_at": "2026-12-17T10:37:00Z", "reason": null, ... |
| 2026-12-17T10:37:00+00:00 | EventType.CONTRACT_DEFAULTED | 1fe68c07-f7a1-480b-8b88-550fbff8e65f | {"completes_contract": null, "contract_id": "1fe68c07-f7a1-480b-8b88-550fbff8e65f", "defaulted_at": "2026-12-17T10:37:00Z", "fill_ratio": 0.0, "runs_after": null, "runs_before": null, "settlement_event_id": "bc4f116f-... |
| 2026-12-17T10:50:00+00:00 | attestation.material_submitted |  | {"case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "digest": "5cc3c5d9bb52f8a36017a20fd7b834d059cc8279a6b8c1030a1e67d20dec10d0", "material_id": "80575236-3af4-423a-96ca-0fcd260c9af1", "replaces_material_id": null, "s... |
| 2026-12-17T10:50:00+00:00 | attestation.material_submitted |  | {"case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "digest": "f507cf5f993628cc9dc12ebd7504a10d93c1decf877f6e79991e2c788a51d12b", "material_id": "e817b29d-8f47-4893-9b8b-fccd8aac1c0c", "replaces_material_id": null, "s... |
| 2026-12-17T10:50:00+00:00 | attestation.material_submitted |  | {"case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "digest": "c136338b593b1dc1db2675cc937be8dbf895f559976138c2771e05201a3e9ec8", "material_id": "db1eae58-af11-45ea-912b-fdd760f633f6", "replaces_material_id": null, "s... |
| 2026-12-17T10:50:00+00:00 | attestation.material_submitted |  | {"case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "digest": "7629b2b912cc4d901276de5e4f2e487ccd7a153430f1a71e070e500f55becc3b", "material_id": "3bb9d321-04cc-43d5-a222-83935f384692", "replaces_material_id": null, "s... |
| 2026-12-17T10:50:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": "43fb479a-62b3-45cc-be37-6e4db88a5acb", "from_account": "user:b", "kind": "CHALLENGE_DEPOSIT", "payment_key": "challenge:43fb479a-62... |
| 2026-12-17T10:50:00+00:00 | attestation.challenge_submitted |  | {"appeal_of": null, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": "43fb479a-62b3-45cc-be37-6e4db88a5acb", "claim_id": null, "deposit_amount": 300.0, "late_evidence": false, "materials": ["3aca4716... |
| 2026-12-17T11:00:00+00:00 | attestation.service_exiting |  | {"note": "停止接受新担保，既有 B7 案继续处理", "service_id": "agency:guarantor"} |
| 2026-12-17T11:40:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": null, "from_account": "attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow", "kind": "FEE_RELEASE", "payment_key": "case:d6... |
| 2026-12-17T11:40:00+00:00 | attestation.claim_issued |  | {"basis": {"adapter_id": "offline:deterministic", "basis": "independent_review", "caveat": "independent review limited to materials authorised to the reviewer under the accepted proposition", "conflict": false, "mater... |
| 2026-12-17T11:40:00+00:00 | attestation.challenge_ruled |  | {"appeal_deadline": null, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": "43fb479a-62b3-45cc-be37-6e4db88a5acb", "conclusion": "FOUND", "final": true, "new_claim_id": "c0cb19b8-44db-494a-ae01-b094b... |
| 2026-12-17T11:40:00+00:00 | attestation.payment |  | {"amount": 300.0, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": "43fb479a-62b3-45cc-be37-6e4db88a5acb", "from_account": "attestation:case:d60889b8-175b-4704-b4c3-934810f1772d:escrow", "kind": "DEP... |
| 2026-12-17T11:40:00+00:00 | attestation.payment |  | {"amount": 100.0, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": "43fb479a-62b3-45cc-be37-6e4db88a5acb", "from_account": "agency:guarantor:bond", "kind": "REVIEW_FEE", "payment_key": "challenge:43f... |
| 2026-12-17T11:40:00+00:00 | attestation.payment |  | {"amount": 2400.0, "case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "challenge_id": "43fb479a-62b3-45cc-be37-6e4db88a5acb", "from_account": "agency:guarantor:bond", "kind": "GUARANTEE_PAYOUT", "payment_key": "challe... |
| 2026-12-17T11:40:00+00:00 | attestation.case_closed |  | {"case_id": "d60889b8-175b-4704-b4c3-934810f1772d", "reason": "responsibility period ended; case closed"} |
| 2026-12-17T11:42:00+00:00 | attestation.service_exited |  | {"note": "既有案件已全部处理完毕", "service_id": "agency:guarantor"} |

## 数据表计数

```json
{
  "accounts": 42,
  "attestation_adapter_calls": 5,
  "attestation_bond_reservations": 7,
  "attestation_cases": 7,
  "attestation_challenges": 4,
  "attestation_claims": 8,
  "attestation_decisions": 5,
  "attestation_materials": 28,
  "attestation_payments": 30,
  "attestation_quotes": 8,
  "attestation_reviews": 4,
  "attestation_services": 3,
  "auth_claims": 15,
  "chat_intro_fee_quotes": 0,
  "chat_messages": 2,
  "chat_threads": 2,
  "company_disclosures": 0,
  "company_facts": 0,
  "company_history": 7,
  "contract_agent_context": 0,
  "contracts": 12,
  "events": 210,
  "game_meta": 0,
  "ledger_entries": 90,
  "market_trades": 7,
  "news": 19,
  "news_chains": 0,
  "news_deliveries": 3,
  "news_evidence_case_submissions": 3,
  "news_evidence_contract_bindings": 0,
  "news_evidence_declarations": 3,
  "news_evidence_disclosures": 0,
  "news_evidence_items": 16,
  "news_evidence_packs": 3,
  "news_follows": 0,
  "news_market_shelves": 0,
  "news_ownership": 3,
  "news_scenario_meta": 0,
  "news_users": 44,
  "orders": 168,
  "positions": 58,
  "proposals": 0,
  "request_idempotency": 39,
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
