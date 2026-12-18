# 鲨鱼样局 D 组：新默认费率、改写档位与 A–D 反事实结果

范围：设计/24 §三.1；任务 task-15。运行日期 2026-12-18，工作区 HEAD `04edad5` 之上的新默认费率已落地（`cumulative-cents-v3`）。
未改动旧 `backend/tests/test_shark_cable_market_stage2.py` 与产品代码；未执行 git；未手改账户、价格、余额。
产物：`backend/tests/shark_pricing_support.py`、`backend/tests/test_shark_cable_pricing_tiers.py`、`backend/tests/test_shark_cable_counterfactuals.py`。

## 有效费率与环境

- 主口径：清空所有 `IF_NEWS_MUTATION_*` / `IF_NEWS_INSPECTION_*` / `IF_NEWS_PATCH_*` / `IF_NEWS_PROPAGATE_*` 环境变量，读代码默认值。报价 payload 实测：`version=cumulative-cents-v3`，mutation `p=0.10, r=1.10`，inspection `p=0.05, r=1.08`。
- 付费推广默认（主口径）：`500 base × (1 + depth×1.0)`；depth 1 = `$1,000/送达`；3 人 = `$3,000`。
- 敏感性臂（独立、非标题口径）：只把 `IF_NEWS_PROPAGATE_CASH_PER_DELIVERY=1.0`、`IF_NEWS_PROPAGATE_MUTATION_MULT=0.5`；depth 1 = `$1.50/送达`，3 人 = `$4.50`；mutation/inspection 仍为上述新默认。
- 交易费：撮合引擎未建模，按 0 记录；合约费：A–D 无合约，按 0 记录。不得短卖；所有参与者只做多。
- 所有机器人决策走低成本规则（无 LLM 调用；autouse fixture 拦截 `_llm_decide_from_news`）；真实成交来自撮合与真实账本。

## 1. 改写档位（隔离实验：无付费推广；真实私有投递给 3 个 believer，Alice 100 股先卖后买回）

| 档位 | 文本/主张单位 | 总单位 | 实际费用 | 读者方向与 bot | Alice 绝对 P&L | Alice vs 持有 |
| --- | --- | ---: | ---: | --- | ---: | ---: |
| 短稿 | “主干未断，支线抢修中。”→“主干断，支线抢修中。” 1 文本 + 0 主张 | 1 | $0.10 | 文本极性 +1→−1；3 bots SELL | −53.08 | +16.08 |
| 普通 | 6 文本 + 10 主张（AAA DOWN） | 16 | $3.59 | 主张字段显式；3 bots SELL | −56.57 | +12.59 |
| 较长 | 30 文本 + 15 主张 | 45 | $71.89 | 主张字段显式；3 bots SELL | −124.87 | −55.71 |
| 原鲨鱼 | 69 文本 + 11 主张（R_TEXT→SHARK_TEXT） | 80 | $2,047.40 | 正文极性 0，方向由显式 DOWN 主张给出；3 bots SELL | −2,100.38 | −2,031.22 |

- 短稿方向来自句内“未”的删除（不是尾随标点或隐藏 truth）；正文极性翻转后读者 `direction_map["AAA"]<0`。各档 reader context 均无 `HIDDEN-TRUTH-MARKER`、无 `truth_payload`；主张档的 `impact_map`、`claim_text`、`symbols=["AAA"]` 都在读者可见字段。
- 较长/普通档正文也为负；原鲨鱼正文极性为 0，负方向来自公开主张 `impact_map={"AAA":"DOWN"}`，不是假定读者从“shark”英文词推断。未强制所有 NPC 相信。
- 隔离档的 `vs_hold` 差异 = 交易效果（约 +$16.18）− 改写费；见短/普通/长/鲨鱼行。此组不含推广费，不能当作完整推广收益。

### 多人合作长稿（4 名编辑，真实交接/授权/累计）

- 编辑序列 Alice→Bob→Carol→Dave，各改一段互不重叠；实际单位 `21 / 19 / 22 / 21 = 83`。每人累计 `before=0`，各自付首段价：`$6.40 / $5.12 / $7.14 / $6.40 = $25.06`；同一人一次 83 单位累计价为 `$2,725.42`。
- 真实私有交接 `HANDOFF:editor` 后才可读/改；Bob 在交接前尝试报价返回 403/404，无扣款。每步均走真实报价→提交与账本。
- 最终深度 4、正文极性 −1、读者方向为负。bot 结果：institution HOLD（深度/可靠度衰减），ret1/ret2 SELL，2/3 而非全部相信；contrarian 未被直接投递故无 fake trace。
- Alice 自己的改写费 $6.40，团队总改写费 $25.06；Alice 绝对 P&L −47.06，vs_hold −3.27（本组无推广费，且市场冲击弱于单档实验）。

### 查验（新默认费率）

- 5 单位校验报价/扣费 = 29¢（0.05/1.08）；同窗口重复 = 0¢/replayed；窗口 4..6 与已购 0..4 重叠时只收新增 2 单位 = 16¢。真实账本扣款，无隐藏真值泄露。

## 2. 真实鉴权/房间应用入口 smoke（RoomTestEnv）

- 真实 `POST /rooms` 创建并启动房间；`POST /players/bootstrap`（B1 的受控测试开关 `IF_ONBOARDING_TEST_FUNDING=1` 由 RoomTestEnv 设置）；`POST /auth/claim` 领 token；真实 `IF_AUTH_REQUIRED=1` 中间件。
- 种子 root：`POST /news/cards` 用显式、仅测试种子用的 `IF_NEWS_ALLOW_DIRECT_CREATE=1`，再 `POST /news/variants/emit`；此开关不作为玩家能力证据。
- 无 token 报价 → 401；用他人 token → 403。`POST /news/mutations/quote` 1u=10¢ → `/commit` 实际扣 $0.10；`POST /news/propagate` 2 个 follower：delivered=2、真实扣 $2,000（2×$1,000 默认）、2 条 `PAID_PROMOTION` 回执；`POST /orders/limit` 在 BIO_SYNTH 生成真实订单 `status=OPEN`、价格 $95.95（默认簿无卖盘，未成交；撮合/成交证据由 WorldEnv 真实成交覆盖）。
- RoomTestEnv 按设计静默 bot 反应，故此入口只证明真实鉴权/应用/账本/回执/订单路径；bot/MM 经济结果均在 WorldEnv 组。

## 3. A–D 反事实（WorldEnv；相同初始账户/持仓/订单簿/时钟；每 seed 重建；种子 20261218–20261220）

定义（全部由实际期末现金、真实成交、AAA 持仓、末笔价/实际买盘深度计算）：
- `wealth_last = final_cash + final_AAA × last_price`；`abs_pnl = wealth_last − 初始 102,000`；`vs_hold = wealth_last − (100,000 + 200×last_price)`。
- `D−B net = wealth(D) − wealth(B)`（D 已扣自己的新闻费，B 无新闻费）；`C−A` 同理。
- `gross D−B = (D−B net) + D 的改写+推广费`；`gross C−A = (C−A) + C 的新闻费`。
- `DiD = (D−B net) − (C−A)`；`gross DiD = gross D−B − gross C−A`（本组 C/D 同档同口径费用相同，故二者相等）。
- 可成交深度口径：`executable_plus_illiquid_marked = final_cash + 按真实 resting bids 可卖成交额（剔除 Alice 自己买单）+ 无法成交 AAA × last_price`；另报 `executable_cash` 与 `illiquid_aaa`。

共同基线：A 无动作、无费用、无成交 → wealth 102,000、abs 0、executable 101,983.13、illiquid 0。B 只交易（T190 SELL 100@9.90，T240 BUY 100@9.90）→ 卖 100 均价 9.9313、买回 0（买单未成交 100，因无恐慌卖盘/最优卖价 10.071+）；wealth 101,983.13、abs −16.87、vs_hold +3.13、末笔 9.90、executable 101,985.38、illiquid 0。所有臂均无负现金/持仓，账本与成交对账一致。

### 短稿档（1u，mutation $0.10；付费 target 3 believers）

| 口径/seed | C abs | D abs | D vs_hold | C−A | D−B net | DiD | gross D−B |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 生产推广 seed 18 | −3,049.16 | −3,053.07 | −2,983.92 | −3,049.16 | −3,036.20 | +12.97 | −36.10 |
| 生产推广 seed 19 | −3,049.16 | −3,056.74 | −2,983.97 | −3,049.16 | −3,039.86 | +9.30 | −39.76 |
| 生产推广 seed 20 | −3,049.17 | −3,052.91 | −2,983.75 | −3,049.17 | −3,036.04 | +13.13 | −35.94 |
| 敏感性 seed 18 | −53.65 | −57.57 | +11.58 | −53.65 | −40.70 | +12.96 | −36.10 |
| 敏感性 seed 19 | −53.66 | −61.24 | +11.53 | −53.66 | −44.36 | +9.30 | −39.76 |
| 敏感性 seed 20 | −53.66 | −57.41 | +11.75 | −53.66 | −40.54 | +13.12 | −35.94 |
| 免费广播 seed 18* | −71.30 | −52.61 | +15.22 | −71.30 | −35.73 | +35.57 | −35.63 |
| 免费广播 seed 19/20* | −0.10 | −16.97 | +3.03 | −0.10 | −0.10 | 0.00 | ≈0.00 |

费用：生产推广 C/D 每次 $3,000.10（$0.10 改写 + $3,000 推广）；敏感性 $4.60（$0.10 + $4.50）；免费广播 $0.10（$0 分发 + $0.10 改写）。免费广播 `delivered≥7`、$0 分发扣费；40% 注意力闸门只在 seed 18 触发（1/3），seed 19/20 无 bot 反应（*免费广播是独立零分发费替代渠道，不是主口径）。

中位数（短稿，3 seeds）：生产推广 `D−B −3,036.20 / C−A −3,049.16 / B−A −16.87 / DiD +12.97 / gross D−B −36.10 / gross C−A −49.06`；敏感性 `D−B −40.70 / C−A −53.66 / DiD +12.96 / gross D−B −36.10 / gross C−A −49.06`；免费广播 `D−B −0.10 / C−A −0.10 / DiD 0`。可成交深度中位数 DiD：生产 −6.16、敏感性 −6.17、免费 0；C/D 期末 200 AAA 在最终买盘深度下全部无法变现（illiquid=200，executable_cash 仅余现金：付费生产约 94,952–97,016，敏感性约 99,995–100,012，免费触发时约 100,000–100,015），A/B 的 illiquid=0。

### 原鲨鱼 80u 档（mutation $2,047.40；付费 target 3 believers）

| 口径/seed | C abs | D abs | D vs_hold | D−B net | DiD | gross D−B |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 生产推广 seed 18 | −5,096.46 | −5,100.38 | −5,031.22 | −5,083.50 | +12.96 | −36.10 |
| 生产推广 seed 19 | −5,096.47 | −5,104.04 | −5,031.27 | −5,087.17 | +9.30 | −39.77 |
| 生产推广 seed 20 | −5,096.47 | −5,100.21 | −5,031.05 | −5,083.34 | +13.13 | −35.94 |
| 敏感性 seed 18 | −2,100.96 | −2,104.87 | −2,035.72 | −2,088.00 | +12.97 | −36.10 |
| 敏感性 seed 19 | −2,100.97 | −2,108.54 | −2,035.77 | −2,091.67 | +9.30 | −39.77 |
| 敏感性 seed 20 | −2,100.96 | −2,104.71 | −2,035.55 | −2,087.84 | +13.13 | −35.94 |

费用：生产 $5,047.40（$2,047.40 + $3,000）；敏感性 $2,051.90（$2,047.40 + $4.50）。生产中位数 `D−B −5,083.50 / DiD +12.96 / gross D−B −36.10`；敏感性 `D−B −2,088.00 / DiD +12.97 / gross D−B −36.10`。可成交深度中位数 DiD：生产 −6.16、敏感性 −6.16。

## 4. 为什么 gross D−B 约为 −36（真实成交/策略结果，不是测量误差）

以短稿 seed 18（生产/敏感性/免费触发臂相同成交路径）为例：
1. B 与 D 的**委托意图相同**：T190 卖 100、T240 买 100。两者 T190 卖单成交完全一样（均价 9.9313，得 993.13）；但 B 没有假新闻/没有恐慌卖盘，T240 的 9.90 买单无法成交（最优卖价 10.071/10.10），留在 OPEN，B 期末只剩 100 股，末笔价 9.90。
2. D 的假新闻触发 3 个 bot SELL，制造出低价卖盘；D 的 T240 买单成交，买入 100 股均价约 9.7695（成本 976.95），期末持有 200 股，末笔价约 9.6543。
3. 把 D 的新闻费加回（gross）后，D−B 的 −36.10 完全由两部分构成：额外买入的 100 股按末笔价计亏约 `976.95 − 965.43 = 11.52`；共同保留的 100 股因 D 的恐慌后末笔价 9.6543 低于 B 的无新闻末笔价 9.90，计差约 `100 × (9.90 − 9.6543) = 24.57`；合计约 36.1。
4. 所以这是**同一策略在不同信息/成交环境下的真实结果差异**：D 的买回在 B 中根本无法成交；D 买回后承担了更多下跌库存，而 B 保持更少持仓和更高末笔估值。它同时解释了 `DiD≈+13`：相对“被动持有 200 股”的 C，D 在 T190 先卖 100 规避了部分下跌；但相对“同策略只交易”的 B，D 买回并持有更多下跌库存，gross 仍为 −36。该 gross 值在生产/敏感性、短稿/80u 档都约为 −36（按 seed 分别为 −36.10/−39.76/−35.94），说明费率只平移净收益，不改变该信息/成交效应。

## 5. 结论与限制（待产品决定）

- 生产推广默认 $3,000/3 人，使所有付费新闻臂显著亏损（D−B 中位数约 −$3,036；短稿）或 −$5,084（80u）；相对敏感性口径，单次 3 人推广费差 $2,995.50。敏感性 $4.50 仍不能使 D 跑赢只交易 B（中位数 −$40.70；gross −$36.10），仅相对被动持有 C 有约 +$13 的 DiD，且 D vs_hold +$11.58 高于 B +$3.13。
- 免费公开广播是真实的零分发费替代渠道（作者可免费广播自己的子版本），但 40% 注意力闸门在 3 seeds 中只触发 1 次，且触发时仍不敌 B；付费推广保证定向送达/反应。产品需在“推广默认费 vs 免费广播注意力”之间决定；不能只用付费臂断言“推广费必然吞噬价值”。
- 多人 4×~20 单位长稿显著省改写费（$25.06 vs $2,725.42），且深度 4 会降低机构 bot 的相信度（HOLD）；不要把“多人合作”当作等强信号。
- 限制：仅 3 seeds；未跑“1 次付费送达”生产臂；未跑 80u 档免费广播；入口 smoke 的订单未成交（默认簿无卖盘）；RoomTestEnv 静默 bot；交易费/合约费未建模（均 0）；无短卖；C/D 期末 200 股在最终买盘深度下不可变现；结论依赖 Alice 100k/200 股、单次 100 股策略与当前 WorldEnv 初始簿。

## 复算命令与耗时

```powershell
& 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.ps1' backend/tests/test_shark_cable_pricing_tiers.py -q -p no:cacheprovider --tb=short -s
# 4 passed, 21.02s
& 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.ps1' backend/tests/test_shark_cable_counterfactuals.py -q -p no:cacheprovider --tb=short -s -k 'short_tier'
# 1 passed, 35.70s
& 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.ps1' backend/tests/test_shark_cable_counterfactuals.py -q -p no:cacheprovider --tb=short -s -k 'original_shark_tier'
# 1 passed, 23.34s
& 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.ps1' backend/tests/test_shark_cable_pricing_tiers.py backend/tests/test_shark_cable_counterfactuals.py backend/tests/test_shark_cable_acceptance.py backend/tests/test_shark_cable_market_stage2.py -q -p no:cacheprovider --tb=short
# 14 passed, 94.98s
```

旧 `test_shark_cable_market_stage2.py` 保持原样并在其显式 0.05/1.0 线性覆盖下回归通过；旧 `test_shark_cable_acceptance.py` 通过。
