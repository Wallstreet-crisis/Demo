# 11 Codex 独立复核指南（设计 24 本轮）

> 面向独立复核者：不需要信任本轮任何报告，只需按下列步骤从提交/工作树复现。  
> 环境：`E:\GitClone\Demo`；Python `E:\CondaEnvs\ifrontier\python.exe`；分支 `feature/presence-pause`；开工 HEAD `04edad5`；本轮提交见 01。**未 push**。  
> 注意：工作区保留了用户未提交 WIP（`api.py` 托管/同步新闻注册、`infra/llm/client.py`、`user_hosting_agent.py`、设计文档）。本轮的 `api.py` 提交是过滤后的 onboarding-only 版本；工作区 `git diff HEAD -- api.py` 应只剩 WIP（约 69 行）。若在干净 checkout 复核，部分既有房间测试可能依赖该 WIP 的同步新闻注册（见 10）；B1 新测试不依赖。

## 1. 先看什么（10 分钟）

1. 读 `设计/24-情报费率与多人经济样局任务书.md` 与根 `开发协作规范.md`。
2. 读本目录 `README.md`、`02-设计与实现偏差.md`、`03`–`09`、`10`、`11`。
3. 原始数据：`experiments/REPORT.md`、`experiments/费率与样局结果表.md`、`shark-round24-results.md`、`thirteen-lies-round24-results.md`、`experiments/results.json`。
4. `git log --oneline 04edad5..HEAD` 对 01 的 7 个提交；`git show --stat <hash>` 核对范围。
5. 指纹（真实存档未动）：
   ```powershell
   $paths = @('backend\data\ledger.db','global_studio.db','backend\global_studio.db')
   foreach($p in $paths){ if(Test-Path $p){ $f=Get-Item $p; $h=(Get-FileHash $p -Algorithm SHA256).Hash; "{0}`t{1}`t{2}`t{3}" -f $p,$f.Length,$f.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'),$h } }
   ```
   期望见 10 §1：`ledger.db` 50,663,424 / 13:49:15 / `8FF0A01F...A3DE0`；根 `global_studio.db` 73,728 / 13:49:15 / `89762187...E65192`；`backend/global_studio.db` 98,304 / 12-17 16:19:27 / `00474039...E59DF`。

## 2. 复现命令（本机 DSH 包装，隔离临时库）

> 包装脚本：`pytest-tmp-check\run-pytest.cmd`（等价于标准 pytest + 隔离环境/TMP，非交付物；直接 `python -m pytest` 也可在正常环境运行）。

### 2.1 分组定向（快速）

```powershell
$r = 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.cmd'
# 计费/数值安全（预期 16 passed，~18-20s）
& $r backend/tests/test_news_pricing_safety.py -q -p no:cacheprovider --tb=short
# 入局（预期 11 passed，~23s）
& $r backend/tests/test_player_onboarding_funding.py -q -p no:cacheprovider --tb=short
# 发行/披露（预期 11 passed，~23s）
& $r backend/tests/test_news_issuance_boundaries.py backend/tests/test_news_disclosure_retelling.py -q -p no:cacheprovider --tb=short
# 世界大战正式房间（预期 7 passed，~36s；模板重映射 3 + 正式闭环 4）
& $r backend/tests/test_world_action_template_remap.py backend/tests/test_world_war_formal_room_closure.py -q -p no:cacheprovider --tb=short
# 鲨鱼新费率（预期 6 passed；tiers 4 + counterfactuals 2；旧 stage2 一起跑 14 passed，~95s）
& $r backend/tests/test_shark_cable_pricing_tiers.py backend/tests/test_shark_cable_counterfactuals.py backend/tests/test_shark_cable_acceptance.py backend/tests/test_shark_cable_market_stage2.py -q -p no:cacheprovider --tb=short
# 十三个人的谎言（预期 7 passed，~51s）
& $r backend/tests/test_thirteen_lies_min.py backend/tests/test_thirteen_lies_full.py -q -p no:cacheprovider --tb=short
# 平衡实验定向（预期 11 passed，~29s）
& $r backend/tests/test_intelligence_balance_experiments.py -q -p no:cacheprovider --tb=short
```

### 2.2 全量回归（较慢）

```powershell
& 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.cmd' backend/tests -q -p no:cacheprovider --tb=short *> pytest-tmp-check\round24-full.log
```
- 期望计数/耗时/已知 xfail/skip 以 10 §1 为准（开工基线为上一轮 1041 passed / 1 skipped / 3 xfailed / 774s；本轮新增 69 项测试并迁移旧测试，最终数字见 10）。
- 不要传尾部 `.`；长任务用后台；`pytest-tmp-check` 是忽略目录。

### 2.3 全量平衡实验重算（可选，约 332s）

```powershell
E:\CondaEnvs\ifrontier\python.exe backend\tools\intelligence_balance_experiment.py --profile full `
  --out "验收记录\情报费率与多人经济样局\experiments" --workdir pytest-tmp-check\balance-full-rooms
# 仅重生成 Markdown（用已有 JSON）：
E:\CondaEnvs\ifrontier\python.exe backend\tools\intelligence_balance_experiment.py --from-json "验收记录\情报费率与多人经济样局\experiments\results.json"
```
- 输出有效费率逐行记录、`meta.real_db_before/after`；设计 24 金表 26/26；总 468 次运行、100 组、0 错误。

## 3. 逐项检查表（重点看行为，不只看测试绿）

### 3.1 计费/数值（对应 03、05）

- [ ] 旧默认 `p=1,r=2`：56 单位报价成功、57 单位返回业务错误（不是 `OverflowError`）；56 提交被 `PRICE_LEDGER_PRECISION` 拒绝且无扣款/版本/进度/报价消费；57 无副作用。
- [ ] 新默认 69/80/100：改写 `$716.95/$2,047.40/$13,779.61`，查验 `$125.88/$294.35/$1,374.23`；与设计表一致。
- [ ] 新默认 337/338、旧 46/47；4096/8192 快速 `PRICE_OUT_OF_RANGE`；免费/重放查验 0 费且绕过上限。
- [ ] 修改费率/上限 env 后旧报价 `QUOTE_STALE`；历史版本/进度/账本不变；旧房不自动迁移。
- [ ] 检查 `services/news_mutation_pricing.py` 的 `checked_cost_cents`/`_ledger_cash`，确认所有报价/提交/旧路由/查验路径都走检查；`PricingPolicy.cumulative_cents` 仍纯精确。
- [ ] 关注偏差：56 可报价但 `chargeable=false`；`cost_cash` 仅展示；window/text env 未入快照。

### 3.2 入局（对应 04）

- [ ] 默认房 `POST /players/bootstrap`：不带 caste/funds 新玩家得到服务端抽签（0.1/0.3/0.6）与对应现金/持仓；客户端 `caste_id` 或 `initial_cash` 返回 400。
- [ ] 已有账号 bootstrap：匿名/坏/跨房 token 401，他人 403；正确同房 token 200 同一快照、不加钱；并发首次只发一次；`/rooms/join` 只返回 status/caste；`GET /players/{id}/account` 缺失 404 不建号。
- [ ] `choose` 模式仅允许房间配置集合；`/debug/create_player`、合法 caste、受控测试 flag 保留；`author` 保留身份 403（旧模拟 ADMIN 已移除）。
- [ ] 前端 `OnboardingPage.tsx` 不再传 caste / 不再客户端抽签，展示服务端 `caste_id`；`types.ts` 已移除 join 的 cash/positions。
- [ ] 关注残余：首次入局公开可刷号；hosting WIP 独立 funding 路径；`/rooms` 配置公开豁免。

### 3.3 发行/披露（对应 02 §3、B2 报告）

- [ ] 同一空卡首次根免费；已有根后非可信发布者/所有者 `/news/variants/emit` 409 `CARD_ALREADY_ISSUED`，改走父链计费或新卡；未激活 MANUAL/库存卡 `MARKET_ACTIVATION_REQUIRED`；系统排期/预写卡 `SYSTEM_SCHEDULED_CARD`；无关角色 404。
- [ ] 可信系统（system/author/gm/gm:*）正式更正/新根仍可用；旧 `/news/cards/{id}/activate` 首根、市场购买/激活首根、排期首根正常；父链计费改写/legacy mutate 正常。
- [ ] 市场 `disclose:false` 原件/同源子版：买家（即便是作者/所有者）广播/证据 PUBLIC 被拒；`disclose:true` 持有人可发；转卖后旧持有人被拒、新持有人可发；可信系统/已公开版本例外；配置 env=0 可回退旧行为。
- [ ] 新独立卡（不同源）可转述、可广播；同源子版在根未公开时被拒；根已公开后非作者私密接收者仍不可泄漏，作者可发。
- [ ] 证据 `READERS`/`CASE` 私有披露仍可作证明；`verify`/receipt 仅持有人；`reference_receipt` 不解析市场回执；无独立公开签名验证器（诚实边界）。
- [ ] 关注残余：付费 `/news/propagate` 仍可扩散 disclose:false 原件/子版；AUTO_CHAIN 自动广播；玩家直接 HTTP 新卡入口仍限 GM/author（转述走服务层/用户能力）；旧证据 pack 快照回落。

### 3.4 世界战（对应 08）

- [ ] `world_action.card_id` 包内 local id 在 Studio import → 房间 snapshot → store item 中映射为实例 id；反向/导出回 local；`external:` 往返；旧 `scn:`/UUID 保留；未知 bare 报 `DANGLING_CARD_REFERENCE`；非字符串报 `INVALID_WORLD_ACTION_CARD_REF`。
- [ ] 正式主链真实跑通：Studio import → `/rooms` → pin 模板 → catalog/purchase（含同 key 重放）→ 转售/销毁 → consume → 事实/plot/publication/report card → tick 剧情卡/引导 → 6 bot cohort + mm:1 真实订单/成交 → 同 key 重放/异 key 409/重启不重播 → 第二战/aftermath/plot SUCCESS。
- [ ] 直接事实报告已送达但无 `world.fact.reacted`/无 bot 订单；只有剧情卡投递/引导产生一次反应（single-owner）；standalone 无链接卡默认 report-only。
- [ ] 报告 `BROADCAST_FAILED`、bot `REACTION_FAILED` 不回滚 fact/凭证/卡；重试不重复；发布硬失败才回滚。
- [ ] 关注残余：卡片广播后 bot 失败不自动重试；无做市商破产分支；带命名空间未知 raw id 兼容；无玩家假新闻正式 HTTP 用例（旧 RUMOR 测试回归）。

### 3.5 鲨鱼 / 十三人 / 平衡（对应 06/07/09）

- [ ] 旧 `test_shark_cable_market_stage2.py` 未改且通过（旧线性 0.05/1.0）；新 D 测试用实际默认（v3、0.10/1.10、0.05/1.08、推广 500/1.0）；敏感度臂只改推广 1.0/0.5 且标注。
- [ ] D 的 A–D 同 seed 初始状态一致；A 无动作/B 只交易/C 只发稿/D 同交易+稿；费用/成交/未成交/持仓/可成交深度/DiD 真实；核对 `gross D−B≈−36.10` 的成交解释（D 买回成交、B 买回未成交）。
- [ ] E 的 13 人/9 人真实链路：B 正路径、A 单人、C 泄露、D 先发反证、E 成交后反证、F 流动性不足+分成误触发、G 现金利润条款、H 价格自触发、P 付费推广；契约/证据/attestation 实际结果；`llm_calls==0`；对账 `ok=true`。
- [ ] F 的 `vs_hold` 与 D 的 `D−B` 口径差异；多 seed（5/3）；有效费率逐行；`results.json` 的 real_db_before/after；gold 26/26。
- [ ] 关注解释：
  - 生产推广 500/1.0 是压倒性成本；D 在 3 seeds 中生产/敏感度都未跑赢只交易 B，但相对持有有 DiD +$13；F 的 `vs_hold` 在 cheap 付费 1 字/300 股下 +46.35（与 D 口径不同，不能互证）。
  - 广播组 40% 全广播注意力（pass/fail），单次可能空轮；F 免费广播 1 字均值 +20.10、中位 −0.10、正收益 40%，不是稳定正收益。
  - 多来源 3 卡可叠加；同源折叠；长期 4 轮由对手库存约束；不是无限套利。
  - 查后广播反证 5/5 未过注意力闸门（覆盖缺口）；查后付费反证因“暂停”关键词误判而反噬（攻击者 vs_hold 48.57→85.64）；事前预驳有效（付费 −27.59）。不要把“查得起”当“反制有效”。
  - 付费交接与免费社交交接（`/social/follow` + `/news/propagate` spend_cash=None）是真实两条路径；生产深度倍率惩罚合作链；上轮 4.50 仅是测试覆盖。
  - 正路径条件（E）：免费广播/免费社交交接、预挂退出、真实读者+跟随 bot、无抢跑/反证；毛利 $1,000、改写费 $1.81、合作只省 $0.99，分成 480 主要是再分配。

## 4. 推荐复核顺序与预期时间

1. 指纹 + `git log`（1 min）。
2. 分组定向（约 4–5 min；可后台并行单文件）。
3. 全量（约 12–16 min；后台）。
4. 读 02/10 残余；对焦点问题手工探针（例如修改 `IF_NEWS_MUTATION_GROWTH_RATIO=2.0` 后报价/提交、匿名 bootstrap、购买 disclose:false 广播、world_action 本地 id、old stage2）。
5. 可选重跑 balance full（约 5.5 min）。
6. 对照 10 的残余清单判断是否接受；不接受项应记录为**产品/下轮**，不是测试放宽。

## 5. 常见误读

- **D 与 F 的收益数不能相加/互证**：D 是反事实臂差 `D−B`；F 是相对持有 `vs_hold`；仓位、订单簿、策略不同。
- **旧 56 报价成功不等于能扣款**：56 是“可存”边界；实际扣款上限是 2^53-1 分，56 提交被 `PRICE_LEDGER_PRECISION` 拒绝；这是两层边界的显式设计。
- **`chargeable=false` 的报价** `cost_cash` 仅展示近似；`cost_cents` 整数与 `chargeable` 为权威。
- **`test_news_legacy_permission_bypass` 等旧测试显式 pin 旧费率**，不是新默认失败；新默认由 D/E/F/03 测试验证。
- **未提交 WIP 不是本轮回归**：`api.py` WIP（托管/同步新闻注册）保留在工作区；B1 的提交版不含它；评测干净 checkout 时部分既有房间测试可能需该 WIP，见 10 §残余。
- **真实默认库未动**：任何失败请不要用真实库“修复”；测试全部临时隔离。
- **免费广播 pass/fail 随机性**：40% 全广播注意力会空轮；不要用单次结果宣布平衡。
