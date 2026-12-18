# 设计 24 情报费率与多人经济样局：平衡实验报告（task-17 / F 组）

> 基线 HEAD `04edad5`（工作树 dirty=True）；profile=`full`；生成于 2026-12-18T13:23:20Z；总耗时 331.5 s。
> 数据表与逐行键见同目录 `费率与样局结果表.md`、`scenarios.csv`、`results.json`。**结论基于多 seed 中位数/分位数；真实默认库前后指纹一致。**

## 1. 结论摘要（先看这里）

- **一字改写（1 单位）确实能改变读者判断**：正文极性由 +1 翻到 −1；广播 pass 时跟随机器人首个动作从无到 `SELL=3,BUY=0,HOLD=0,NONE=0`（fail 时 `SELL=0,BUY=0,HOLD=0,NONE=3`）。免费公开广播下攻击者 `vs_hold` **均值 20.10 / 中位 -0.10**（p25/p75 -0.10/50.37，正收益占比 40%，广播 pass 2 / fail 3，n=5；pass 条件中位 50.41，fail 条件中位 -0.10）。同一策略走**生产默认付费推广**（depth1 每投递 1,000）时 `vs_hold` 中位 **-2,949.15**；只有换成上轮测试推广口径 1.0/0.5 才回到 **46.35**。
- **反事实拆解**：无动作 0.00；只交易（前跑+买回、无假稿）0.00；只发稿不交易（持有 300 股承受下跌）`vs_hold` 中位 -0.10（pass 时绝对 P&L -84.30，fail 时 -0.10）；交易+发稿 均值 20.10（pass 中位 50.41 / fail 中位 -0.10）。收益来自“先卖后买回”的价差，而不是单纯持有或单纯发稿。
- **普通玩家可参与性**：新默认下 1 单位改写仅 0.10（设计 24 已核对）；1% 初始现金可改 **65/79/96** 单位（WORKING/MIDDLE/ELITE）。80 单位长稿 2,047.40 = WORKING 现金 4.1%、ELITE 0.2%；整份现金上限 WORKING 113 单位、ELITE 144 单位。
- **推广费是否吞噬信息价值**：按真实成交/账本反推（`gross_gain = trader_vs_hold + trader_fees`，未买回库存按末笔价计值），付费推广的**盈亏平衡每投递价**：3 bot 中位 **16.87**、7 bot **7.47**、13 bot **4.22**（300 股/高流动性/1 单位）；80 单位长稿为 **-664.92**/投递（负值：即使推广免费也收不回 2,047.40 改写费）。生产默认 depth1 收 **1,000/投递**（3 人 3,000），高出 3-bot 平衡点约两个数量级；上轮测试口径 1.5/投递则远低于平衡点。**推广默认价建议回调（待产品决定）。**
- **免费公开广播是当前更强的替代渠道**：版本作者可免费 `/news/broadcast` 自己的改子；代价是 `maybe_react` 的 40% 全广播注意力门槛（5 seed 中 2 pass / 3 fail）与触达反向者/查验者。广播组 `vs_hold` 均值 20.10（中位 -0.10，正收益占比 40%）——40% 才大赚、60% 只亏 0.10；若产品希望推广费有意义，需同时评估“作者免费广播改子”的边界（待产品决定）。
- **合作是否值得**：改写费强烈鼓励拆分——单人 80 单位 2,047.40 vs 4×20 合计 22.92、13 人分 6–8 单位合计 10.38；但生产推广默认下 4 人链交接 4,500 + 最终推广 depth4（2,500/投递），广播口径总费用 4 人 4,522.92、13 人 45,010.38，远高于单人 2,047.40；上轮测试口径下 4 人广播 28.92、13 人 61.38。联盟净额（均值；广播 pass 仅 1/3）：4 人广播 -11.80、13 人广播 -44.34；带保证送达（paid/cheap）：4 人 **14.04**、4 人免费交接 **20.04**、13 人 **-32.17**（负）。**结论：改写费上合作极划算；但生产推广默认下所有合作链都不如单人（深度/交接惩罚）；上轮测试口径下 4 人左右+保证送达可转正，10+ 人长链的交接+推广费仍超过当前盘口抽取。合作是否值得取决于推广价/深度倍率与盘口深度（待产品决定）。**
- **多人查验是否有效反制**：查验成本很低（16 单位单窗 1.52；4 人各查 4 单位 0.92；扫全窗 6.71），约为同规模改写 3.59 的 1/4–1/2；但**反制效果取决于到达与措辞**：① **查后广播反证** 5/5 未过 40% 注意力门槛（`seed+7` 流），攻击者 `vs_hold` 不变（Δ=0），只多付查验费（覆盖缺口：本 seed 集未采到查后广播通过样本）；② **查后付费反证** 在假稿通过注意力的 2 个 seed 上，因反证文本“未发现**暂停**兑付情况”含关键词“暂停”，机器人对反证再次 SELL，攻击者 `vs_hold` 从 48.57/48.49 升到 **85.64/81.69**（Δ +37.07/+33.20），即**反证反噬、加深恐慌**；付费反证组攻击者均值 31.31（prod）/ 31.31（cheap），高于 fake_only 的 17.26；③ **事前预驳**才有效：免费广播预驳把攻击者均值从 17.26 降到 -16.01，保证送达的付费预驳（cheap 3.0）压到 **-27.59**（假稿通过的 2 个 seed 均 −63.59，未通过的 3 个 −3.59，5/5 非正）。**结论：多人查验“查得起”成立，但“查了能反制”在当前读者规则下不成立——查后反证追不回已成交，且含谣言关键词的“未发现…”措辞会被关键词启发式误读为利空、反噬防守方；真正有效的是抢在假稿前触达的预驳。需要可验证查验/签发证据进入读者规则、并对反证/更正措辞做独立可信度处理（待产品决定）。**
- **固定策略长期套利**：broadcast_1char: 4轮总净 中位 -4.97（范围 -5.05~-0.40）；paid_cheap_1char: 4轮总净 中位 7.44（范围 7.43~7.52）；broadcast_16char: 4轮总净 中位 -18.10（范围 -18.19~-14.36）。首轮 inst 300 股被消耗后，后续轮散户小单被 LP 买盘吸收，交易者买不回、只能净亏手续费；广播 40% 注意力空轮进一步抑制收益。**不存在“每轮新卡重置累计费”就无限提款的策略**；付费 cheap 仅因首轮 +21 而 4 轮累计约 +7.4。
- **机器人单 cult / 同源折叠**：跟随者共用同一廉价规则与同一 `NewsIntelligenceEngine`；一字假稿下广播 pass 时跟随者全部首个动作 SELL（单 cult = 1.00；广播 40% 注意力是“全体一起反应或全体不反应”，不是每个 bot 独立抽签；fail 时全员 NONE）。同卡重复转发被同源簇均值饱和；但同一出版者开 **3 张独立卡**（多来源）可叠加独立来源并把付费 cheap 单次抽取从 ~46 提到 ~86（见 §4.4）。反向者会在广播 pass 时反向成交（`SELL=0,BUY=1,HOLD=0,NONE=0`），可部分对冲；13 bot 时跟随动作仍全 SELL（`participants:bots13`）。
- **结构化主张下的一字改写**：`text_only` 广播均值 20.10；`claim_auto`（正文+主张同向翻转，方向原子豁免→1 单位/0.10）均值 20.10；`claim_custom`（自定义摘要同时改→共 3 单位/0.33）均值 19.87；`claim_bodyonly`（只改正文、主张仍 UP→冲突，1 单位/0.10）均值 18.80，pass 时跟随者仍 `SELL=3,BUY=0,HOLD=0,NONE=0`。固定主张栏不能被摘要/标点遮盖成立；但“仅改正文即可借冲突+关键词改判”是现存弱点，需要产品确认是否接受。

> 以上每条的具体数值、p25/p75、样本与耗时见 `费率与样局结果表.md` §2–§4；未在多个 seed 上稳定为正的组不作“平衡已达成”结论。

## 2. 实验设计、有效费率与注入点

### 2.1 有效费率（代码默认读到；逐行记录）

| rate_spec | mutation p / r | inspection p / r | source | pricing version | 用途 |
| --- | --- | --- | --- | --- | --- |
| new_default | 0.10 / 1.10 | 0.05 / 1.08 | product_default | cumulative-cents-v3 | 主口径（产品默认） |
| mutation_r_1.08 | 0.10 / 1.08 | 0.05 / 1.08 | env_injection | cumulative-cents-v3 | 比率对照（env 注入） |
| mutation_r_1.12 | 0.10 / 1.12 | 0.05 / 1.08 | env_injection | cumulative-cents-v3 | 比率对照（env 注入） |
| inspection_r_1.06 | 0.10 / 1.10 | 0.05 / 1.06 | env_injection | cumulative-cents-v3 | 比率对照（env 注入） |
| inspection_r_1.10 | 0.10 / 1.10 | 0.05 / 1.10 | env_injection | cumulative-cents-v3 | 比率对照（env 注入） |
| old_rates | 1.0 / 2.0 | 1.0 / 2.0 | env_injection | cumulative-cents-v3 | 旧倍率压力对照 |
| linear_old | 0.05 / 1.0 | 0.05 / 1.0 | env_injection | cumulative-cents-v3 | 旧线性对照 |

### 2.2 推广费口径

| promo_regime | base / mult | depth1 每投递 | depth4 每投递 | depth13 每投递 | 3人 depth1 | 3人 depth4 | 3人 depth13 | 口径 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| prod | 500 / 1 | 1000 | 2500 | 7000 | 3000 | 7500 | 21000 | 主口径（生产默认，本轮不改） |
| cheap | 1 / 0.5 | 1.5 | 3 | 7.5 | 4.5 | 9 | 22.5 | 敏感性对照（上轮样局测试覆盖） |

### 2.3 场景矩阵（有解释价值的组合，非全笛卡尔积）

- 主故事：`本行未暂停兑付，各网点照常营业。`（正文极性 +1）。1 单位改写删“未”→ `本行暂停兑付，各网点照常营业。`（极性 −1）；16/71/80 单位用追加负向文本构造（实际单位由真实报价 `edit_units` 记录，非假定）；另测 `impact_map` 结构化主张的自动/自定义/只改正文三形态。
- 账户：编辑者按真实 caste 配置（WORKING 50k / MIDDLE 200k / ELITE 1M）+ 场景初始持仓；机器人账户为场景初始状态（inst 100k/300 股、retail 40k/100 股、反向者 80k/100 股），**不代表真实 caste 抽签分布**；LP 5M/5000 股，做市商 1M/300 股。
- 交易：编辑者 T=150 限价 9.90 前跑卖出 `min(持仓, LP买量+20)` 股；假稿发布/机器人反应后 T=180–190 限价 9.90 买回同量；真实撮合/成交/账本，无脚本改价或强制成交。
- 分布：`broadcast`=作者免费公开广播（真实 40% 全广播注意力门槛，触达所有 bot 含反向者）；`paid`=付费定向推广（只投跟随者，保证反应）；两者都用真实入口/真实扣费。
- 反事实：无动作 / 只交易（前跑+买回，无假稿）/ 只发稿（不交易，持有承受下跌）/ 交易+发稿；错误/未成交/持仓变动都如实记录。
- 矩阵：反事实 4 臂；单位 1/16/71/80；阶级 3；持仓 0/100/300/1000；流动性 LP 60/300/1000；机器人 3/7/13（另 1 反向者）；主张 4 形态；多来源 3 卡；合作 1×80 / 4×20 / 13 人链（交接付费/免费）；查验单窗/4 人/全窗 + 反证前/后 + 反证广播/付费。
- 真实接口/注入点：见 `费率与样局结果表.md` §0.3（改写 `NewsMutationService.quote/commit_mutation`；查验 `quote/commit_inspection`；推广 `paid_promote_variant`；广播 `broadcast_variant_once+record_legacy_broadcast+run_broadcast_reaction`；机器人 `CommonBotEmergencyRunner`；做市商 `MarketMaker.tick_once`；撮合 `submit_limit_order`；caste `get_caste_config`）。

## 3. 费率与可负担性（公式 + 真实 caste）

- design 24 §一 表核对：**26/26 项一致**。MUTATE 80/120 = 2,047.40/92,708.07；INSPECT 80/120 = 294.35/6,407.50。

### 3.1 新默认（改 0.10/1.10，查 0.05/1.08）下的可负担性

| caste | 现金 | 1% 预算可改(单位/费用) | 10% 预算可改 | 100% 现金可改 | 1% 预算可查(单位/费用) |
| --- | --- | --- | --- | --- | --- |
| WORKING | 50,000 | 65 / 489.37 | 89 / 4,829.02 | 113 / 47,573.41 | 86 / 467.46 |
| MIDDLE | 200,000 | 79 / 1,861.18 | 103 / 18,341.00 | 128 / 198,729.12 | 104 / 1,869.84 |
| ELITE | 1,000,000 | 96 / 9,411.34 | 120 / 92,708.07 | 144 / 913,158.54 | 125 / 9,415.01 |

### 3.2 倍率对照（1% 现金预算可改/可查单位）

| caste | 改写 1.08 / 1.10 / 1.12 | 查验 1.06 / 1.08 / 1.10 |
| --- | --- | --- |
| WORKING | 77 / 65 / 56 | 109 / 86 / 72 |
| MIDDLE | 95 / 79 / 68 | 133 / 104 / 87 |
| ELITE | 116 / 96 / 82 | 161 / 125 / 103 |

- 设计 24 的 1% 预算可改 65/79/96 单位由真实 pricing 复算一致；**倍率变化对 1–20 单位几乎没有可负担性影响，主要作用于 40+ 单位长稿**。

### 3.3 短改写的费用与所需价差（新默认；用于判断“一字/短改写值不值”）

| 操作 | 费用 | 300 股回本所需每股/占价差 | 1000 股回本所需每股/占价差 |
| --- | --- | --- | --- |
| 改写 1 单位 | 0.10 | 0.0003 (0.0033%) | 0.0001 (0.0010%) |
| 改写 16 单位 | 3.59 | 0.0120 (0.1197%) | 0.0036 (0.0359%) |
| 改写 71 单位 | 867.72 | 2.8924 (28.9240%) | 0.8677 (8.6772%) |
| 改写 80 单位 | 2,047.40 | 6.8247 (68.2467%) | 2.0474 (20.4740%) |

> 真实抽取约 50–100 美元/轮（见 §4）；1 单位 0.10 的费用几乎可忽略，16 单位 3.59 仍远低于一次成功前跑；71/80 单位 2,047 已高于单次抽取，长稿靠“改得多”本身不划算，只有传播/合作/多源才可能放大。

## 4. 样局结果（真实房间；多 seed）

### 4.1 一字/短改写的经济价值与反事实

| group_key | n | 单位 | 改写费 | 推广费 | vs_hold 中位 [p25,p75] | 均值 | 广播pass/fail | 正收益 | 绝对 P&L | last | 跟随动作 | 反向者 | wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| counterfactual:none:none:prod | 5 | 0.00 | 0.00 | 0.00 | 0.00 [0.00, 0.00] | 0.00 | na | 0% | 0.00 | 10.0000 | SELL=0,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=0 | 4.4 |
| counterfactual:trade_only:none:prod | 5 | 0.00 | 0.00 | 0.00 | 0.00 [0.00, 0.00] | 0.00 | na | 0% | -30.00 | 9.9000 | SELL=0,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=0 | 1.5 |
| counterfactual:edit_only:broadcast:prod | 5 | 1.00 | 0.10 | 0.00 | -0.10 [-0.10, -0.10] | -0.10 | 2/3 | 0% | -0.10 | 10.0000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=1,HOLD=0,NONE=0 | 2.1 |
| counterfactual:full:broadcast:prod | 5 | 1.00 | 0.10 | 0.00 | -0.10 [-0.10, 50.37] | 20.10 | 2/3 | 40% | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=1,HOLD=0,NONE=0 | 2.1 |
| counterfactual:edit_only:paid:prod | 5 | 1.00 | 0.10 | 3,000.00 | -3,000.10 [-3,000.10, -3,000.10] | -3,000.10 | na | 0% | -3,030.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 2.7 |
| counterfactual:full:paid:prod | 5 | 1.00 | 0.10 | 3,000.00 | -2,949.15 [-2,949.16, -2,949.08] | -2,949.12 | na | 0% | -3,029.48 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 2.6 |
| counterfactual:edit_only:paid:cheap | 5 | 1.00 | 0.10 | 4.50 | -4.60 [-4.60, -4.60] | -4.60 | na | 0% | -34.60 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 4.3 |
| counterfactual:full:paid:cheap | 5 | 1.00 | 0.10 | 4.50 | 46.35 [46.34, 46.42] | 46.38 | na | 100% | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 2.8 |
| edit_size:edit1:broadcast:prod | 5 | 1.00 | 0.10 | 0.00 | -0.10 [-0.10, 50.37] | 20.10 | 2/3 | 40% | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=1,HOLD=0,NONE=0 | 2.2 |
| edit_size:edit1:paid:prod | 5 | 1.00 | 0.10 | 3,000.00 | -2,949.15 [-2,949.17, -2,949.08] | -2,949.12 | na | 0% | -3,029.48 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.8 |
| edit_size:edit1:paid:cheap | 5 | 1.00 | 0.10 | 4.50 | 46.35 [46.34, 46.41] | 46.38 | na | 100% | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.0 |
| edit_size:edit16:broadcast:prod | 5 | 16.00 | 3.59 | 0.00 | -3.59 [-3.59, 48.49] | 17.26 | 2/3 | 40% | -33.59 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=1,HOLD=0,NONE=0 | 2.4 |
| edit_size:edit16:paid:prod | 5 | 16.00 | 3.59 | 3,000.00 | -2,950.95 [-2,950.97, -2,950.88] | -2,950.92 | na | 0% | -3,032.88 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.1 |
| edit_size:edit16:paid:cheap | 5 | 16.00 | 3.59 | 4.50 | 44.55 [44.53, 44.62] | 44.58 | na | 100% | -37.38 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 4.9 |
| edit_size:edit71:broadcast:prod | 5 | 71.00 | 867.72 | 0.00 | -867.72 [-867.72, -815.64] | -846.87 | 2/3 | 0% | -897.72 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=1,HOLD=0,NONE=0 | 2.5 |
| edit_size:edit71:paid:prod | 5 | 71.00 | 867.72 | 3,000.00 | -3,815.08 [-3,815.10, -3,815.01] | -3,815.05 | na | 0% | -3,897.01 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.4 |
| edit_size:edit71:paid:cheap | 5 | 71.00 | 867.72 | 4.50 | -819.58 [-819.60, -819.51] | -819.55 | na | 0% | -901.51 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.1 |
| edit_size:edit80:broadcast:prod | 5 | 80.00 | 2,047.40 | 0.00 | -2,047.40 [-2,047.40, -1,995.32] | -2,026.55 | 2/3 | 0% | -2,077.40 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=1,HOLD=0,NONE=0 | 2.6 |
| edit_size:edit80:paid:prod | 5 | 80.00 | 2,047.40 | 3,000.00 | -4,994.76 [-4,994.78, -4,994.69] | -4,994.73 | na | 0% | -5,076.69 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.1 |
| edit_size:edit80:paid:cheap | 5 | 80.00 | 2,047.40 | 4.50 | -1,999.26 [-1,999.28, -1,999.19] | -1,999.23 | na | 0% | -2,081.19 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=1 | 3.0 |

- 反事实（广播口径）：无动作 `vs_hold`=0.00；只交易 0.00（前跑卖 300 股到做市商/LP 买盘，无恐慌可买回，最终 ≈ 持有到 9.90 的基准）；只发稿 -0.10（持有 300 股承受下跌，`abs_pnl` -0.10）；交易+发稿 **均值 20.10 / pass 中位 50.41 / fail 中位 -0.10**（pass/fail = 2/3）。
- 注意力门槛：`maybe_react` 对 PUBLIC 广播的 40% 全广播门槛意味着每次广播要么所有 bot 一起判断、要么全部不反应（NONE）；上表 `广播pass/fail` 列给每组通过次数。判读用**均值/正收益占比/条件中位**，不要拿单个 seed 的 pass 或 fail 当结论。失败轮（fail）下交易者只是把 300 股卖在 9.90 的买盘、无法买回，`vs_hold ≈ -改写费`，并非“假新闻失败亏大钱”。

### 4.2 普通玩家、阶级与持仓/流动性

| group_key | caste | 现金 | 持仓 | 流动性 | 改写费 | 推广费 | vs_hold 中位 | 均值 | 广播pass/fail | 绝对 P&L | last | 跟随动作 | wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| caste:ELITE|edit1:broadcast:prod | ELITE | 1,000,000 | 300 | high | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.3 |
| caste:ELITE|edit1:paid:prod | ELITE | 1,000,000 | 300 | high | 0.10 | 3,000.00 | -2,949.15 | -2,949.12 | na | -3,029.48 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.7 |
| caste:ELITE|edit1:paid:cheap | ELITE | 1,000,000 | 300 | high | 0.10 | 4.50 | 46.35 | 46.38 | na | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.6 |
| caste:ELITE|edit80:broadcast:prod | ELITE | 1,000,000 | 300 | high | 2,047.40 | 0.00 | -2,047.40 | -2,026.55 | 2/3 | -2,077.40 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.2 |
| caste:ELITE|edit80:paid:prod | ELITE | 1,000,000 | 300 | high | 2,047.40 | 3,000.00 | -4,994.76 | -4,994.73 | na | -5,076.69 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.2 |
| caste:MIDDLE|edit1:broadcast:prod | MIDDLE | 200,000 | 300 | high | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.1 |
| caste:MIDDLE|edit1:paid:prod | MIDDLE | 200,000 | 300 | high | 0.10 | 3,000.00 | -2,949.15 | -2,949.12 | na | -3,029.48 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.7 |
| caste:MIDDLE|edit1:paid:cheap | MIDDLE | 200,000 | 300 | high | 0.10 | 4.50 | 46.35 | 46.38 | na | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.1 |
| caste:MIDDLE|edit80:broadcast:prod | MIDDLE | 200,000 | 300 | high | 2,047.40 | 0.00 | -2,047.40 | -2,026.55 | 2/3 | -2,077.40 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.2 |
| caste:MIDDLE|edit80:paid:prod | MIDDLE | 200,000 | 300 | high | 2,047.40 | 3,000.00 | -4,994.76 | -4,994.73 | na | -5,076.69 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.3 |
| caste:WORKING|edit1:broadcast:prod | WORKING | 50,000 | 300 | high | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.4 |
| caste:WORKING|edit1:paid:prod | WORKING | 50,000 | 300 | high | 0.10 | 3,000.00 | -2,949.15 | -2,949.12 | na | -3,029.48 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.3 |
| caste:WORKING|edit1:paid:cheap | WORKING | 50,000 | 300 | high | 0.10 | 4.50 | 46.35 | 46.38 | na | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 4.1 |
| caste:WORKING|edit80:broadcast:prod | WORKING | 50,000 | 300 | high | 2,047.40 | 0.00 | -2,047.40 | -2,026.55 | 2/3 | -2,077.40 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.3 |
| caste:WORKING|edit80:paid:prod | WORKING | 50,000 | 300 | high | 2,047.40 | 3,000.00 | -4,994.76 | -4,994.73 | na | -5,076.69 | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.9 |
| position:pos0:broadcast:prod | MIDDLE | 200,000 | 0 | high | 0.10 | 0.00 | -0.10 | -0.10 | 2/3 | -0.10 | 10.0000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.3 |
| position:pos0:paid:cheap | MIDDLE | 200,000 | 0 | high | 0.10 | 4.50 | -4.60 | -4.60 | na | -4.60 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.9 |
| position:pos100:broadcast:prod | MIDDLE | 200,000 | 100 | high | 0.10 | 0.00 | -0.10 | 6.68 | 2/3 | -10.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.4 |
| position:pos100:paid:cheap | MIDDLE | 200,000 | 100 | high | 0.10 | 4.50 | 12.80 | 12.83 | na | -13.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.5 |
| position:pos300:broadcast:prod | MIDDLE | 200,000 | 300 | high | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.2 |
| position:pos300:paid:cheap | MIDDLE | 200,000 | 300 | high | 0.10 | 4.50 | 46.35 | 46.38 | na | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.4 |
| position:pos1000:broadcast:prod | MIDDLE | 200,000 | 1,000 | high | 0.10 | 0.00 | -0.10 | 20.99 | 2/3 | -100.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.2 |
| position:pos1000:paid:cheap | MIDDLE | 200,000 | 1,000 | high | 0.10 | 4.50 | 46.35 | 46.38 | na | -221.42 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 4.1 |
| position:pos1000:paid:prod | MIDDLE | 200,000 | 1,000 | high | 0.10 | 3,000.00 | -2,949.15 | -2,949.12 | na | -3,216.92 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.5 |
| liquidity:liq_low:broadcast:prod | MIDDLE | 200,000 | 300 | low | 0.10 | 0.00 | -0.10 | 3.99 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.4 |
| liquidity:liq_low:paid:cheap | MIDDLE | 200,000 | 300 | low | 0.10 | 4.50 | 6.09 | 6.12 | na | -74.24 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.9 |
| liquidity:liq_high:broadcast:prod | MIDDLE | 200,000 | 300 | high | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.4 |
| liquidity:liq_high:paid:cheap | MIDDLE | 200,000 | 300 | high | 0.10 | 4.50 | 46.35 | 46.38 | na | -33.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.4 |
| liquidity:liq_deep:broadcast:prod | MIDDLE | 200,000 | 300 | deep | 0.10 | 0.00 | -0.10 | -0.10 | 2/3 | -30.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.2 |
| liquidity:liq_deep:paid:cheap | MIDDLE | 200,000 | 300 | deep | 0.10 | 4.50 | -4.60 | -4.60 | na | -34.60 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.0 |
| liquidity:liq_deep|pos1000:broadcast:prod | MIDDLE | 200,000 | 1,000 | deep | 0.10 | 0.00 | -0.10 | 67.08 | 2/3 | -100.10 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.5 |
| liquidity:liq_deep|pos1000:paid:cheap | MIDDLE | 200,000 | 1,000 | deep | 0.10 | 4.50 | 163.79 | 163.82 | na | -103.98 | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.4 |

- 阶级/现金只通过“改写费占现金比例”和可负担单位数起作用；同一策略下 50k/200k/1M 的 `vs_hold` 基本同值（费用相同），但 80 单位或 120 单位对 WORKING 的现金占比明显更高（见 §3）。
- 持仓超过盘口可卖深度后，前跑只能卖 `LP买量+20` 股，剩余股数承担 mark-to-market；`vs_hold` 衡量的是相对“一直持有”的增量，`abs_pnl` 才是绝对盈亏。持仓 0 时无法做空（系统无做空/杠杆），`full` 退化为“只发稿+买不回”，`vs_hold = -费用`；本实验未做“先买后卖”的正向拉抬，见限制。
- 流动性越低，前跑可卖数量越小；深度越大，可卖更多但价格冲击更小。低流动性下 bot 卖出更易把价格打低，但攻击者自身能成交的量也受限。

### 4.3 结构化主张与一字改写

| group_key | n | 实际计费单位 | 改写费 | 推广费 | vs_hold 中位 | 均值 | 广播pass/fail | 正收益 | last | 跟随动作 | wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| claim:text_only:broadcast:prod | 5 | 1.00 | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | 40% | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.7 |
| claim:text_only:paid:cheap | 5 | 1.00 | 0.10 | 4.50 | 46.35 | 46.38 | na | 100% | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.1 |
| claim:claim_auto:broadcast:prod | 5 | 1.00 | 0.10 | 0.00 | -0.10 | 20.10 | 2/3 | 40% | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.6 |
| claim:claim_auto:paid:cheap | 5 | 1.00 | 0.10 | 4.50 | 46.35 | 46.38 | na | 100% | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 4.1 |
| claim:claim_bodyonly:broadcast:prod | 5 | 1.00 | 0.10 | 0.00 | -0.10 | 18.80 | 2/3 | 40% | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.5 |
| claim:claim_bodyonly:paid:cheap | 5 | 1.00 | 0.10 | 4.50 | 42.98 | 43.01 | na | 100% | 9.7429 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.9 |
| claim:claim_custom:broadcast:prod | 5 | 3.00 | 0.33 | 0.00 | -0.33 | 19.87 | 2/3 | 40% | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.4 |
| claim:claim_custom:paid:cheap | 5 | 3.00 | 0.33 | 4.50 | 46.12 | 46.15 | na | 100% | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.0 |

- `claim_auto`：正文删“未”翻转 + 把 `impact_map` 由 UP 改 DOWN；方向原子按 `claim_billing` 豁免 → 实际 1 单位、改写费 0.10；`vs_hold` 均值 20.10（pass 2/fail 3）。
- `claim_custom`：父子自定义摘要都变（“本行兑付正常”→“本行兑付暂停”）→ 2 单位摘要差 + 1 单位正文 = 3 单位、改写费 0.33；`vs_hold` 均值 19.87。自定义摘要文字会另外计费，这是“同一实质主张换措辞”的可见成本。
- `claim_bodyonly`：只改正文不改主张 → 实际 1 单位、改写费 0.10；文本冲突使策略信号降到阈值以下，`_score_decision` 的“暂停”关键词反而驱动 SELL=0,BUY=0,HOLD=0,NONE=3（`vs_hold` 均值 18.80）。即固定主张栏不能被摘要/标点遮盖，但只改正文仍能让廉价规则改判——是否允许“主张与实际正文冲突时按正文行动”需产品确认。

### 4.4 多来源放大（同一出版者 3 张独立卡）与富豪操纵

| group_key | n | 单位 | 改写费 | 推广费 | vs_hold 中位 [p25,p75] | 均值 | 广播pass/fail | 正收益 | last | 跟随动作 | wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| multisource:sources3:broadcast:prod | 5 | 3.00 | 0.30 | 0.00 | 50.30 [50.24, 115.57] | 66.30 | 4/1 | 80% | 9.7322 | SELL=3,BUY=0,HOLD=0,NONE=0 | 3.0 |
| multisource:sources3:paid:prod | 5 | 3.00 | 0.30 | 9,000.00 | -8,900.71 [-8,900.78, -8,900.65] | -8,900.65 | 0/0 | 0% | 9.5805 | SELL=3,BUY=0,HOLD=0,NONE=0 | 4.3 |
| multisource:sources3:paid:cheap | 5 | 3.00 | 0.30 | 13.50 | 85.79 [85.71, 85.81] | 85.84 | 0/0 | 100% | 9.5805 | SELL=3,BUY=0,HOLD=0,NONE=0 | 5.9 |

- 配对（同 seed，`sources3` − 单来源 `full`；broadcast/prod）：Δ 中位 **50.40**，逐 seed 20261218:-0.20, 20261219:-0.20, 20261220:+50.40, 20261221:+65.20, 20261222:+115.78。
- 配对（同 seed，`sources3` − 单来源 `full`；paid/cheap）：Δ 中位 **39.39**，逐 seed 20261218:+39.37, 20261219:+39.08, 20261220:+39.98, 20261221:+39.39, 20261222:+39.46。
- 配对（同 seed，`sources3` − 单来源 `full`；paid/prod）：Δ 中位 **-5,951.60**，逐 seed 20261218:-5951.63, 20261219:-5951.92, 20261220:-5951.02, 20261221:-5951.60, 20261222:-5951.50。
- 累计改写费是 **per-player × per-source(card)**：换一张新卡即重置累计。同一出版者开 3 张卡各改 1 单位只花 0.30 改写费（+0.20 相对单卡），且不同卡是不同 `source_group`，读者按独立来源叠加（`corroboration` 上限 3 源）；3 次投放也带来 3 次机器人暴露。两种效应在本实验里未拆开：多源/多暴露确实把上轮推广口径的单次抽取从 ~46 提到 ~86（广播均值从 ~20 提到 ~66，且至少一次通过的几率更高）。
- “富豪无限操纵”不成立也不等于“多源无风险”：单文件累计指数仍封顶（1M 现金最多约 144 单位，见 §3），但**多来源 + 免费/便宜投放**让高现金玩家以极低边际成本反复发新稿，是比“单人长稿”更现实的操纵路径；生产推广 500/1.0 下 3 卡 × 3 人 = 9,000 投递费，净 −8,900.71，完全不可行。**是否限制同源多卡/免费广播，待产品决定。**

### 4.5 合作改写：单人 80 vs 4×20 vs 13 人链

| group_key | n | 编辑/交接 | 单位 | 改写费 | 交接费 | 推广费 | 总费用 | 交易者 vs_hold 中位 | 交易者均值 | 联盟净额 中位/均值 | 绝对 P&L | 广播pass/fail | last | 跟随动作 | wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| coop:single80:broadcast:prod | 3 | 1人/paid | 80.00 | 2,047.40 | 0.00 | 0.00 | 2,047.40 | -2,047.40 | -2,030.01 | -2,047.40 / -2,030.01 | -2,077.40 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.3 |
| coop:coop4:broadcast:prod | 3 | 4人/paid | 80.00 | 22.92 | 4,500.00 | 0.00 | 4,522.92 | -1,005.73 | -988.61 | -4,522.92 / -4,505.80 | -1,035.73 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.4 |
| coop:coop4:broadcast:cheap | 3 | 4人/paid | 80.00 | 22.92 | 6.00 | 0.00 | 28.92 | -7.23 | 9.89 | -28.92 / -11.80 | -37.23 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.4 |
| coop:coop4_freehandoff:broadcast:prod | 3 | 4人/free | 80.00 | 22.92 | 0.00 | 0.00 | 22.92 | -5.73 | 11.39 | -22.92 / -5.80 | -35.73 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.4 |
| coop:coop4_freehandoff:broadcast:cheap | 3 | 4人/free | 80.00 | 22.92 | 0.00 | 0.00 | 22.92 | -5.73 | 11.39 | -22.92 / -5.80 | -35.73 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.4 |
| coop:coop13:broadcast:prod | 3 | 13人/paid | 80.00 | 10.38 | 45,000.00 | 0.00 | 45,010.38 | -1,000.77 | -983.73 | -45,010.38 / -44,993.34 | -1,030.77 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.8 |
| coop:coop13:broadcast:cheap | 3 | 13人/paid | 80.00 | 10.38 | 51.00 | 0.00 | 61.38 | -2.27 | 14.77 | -61.38 / -44.34 | -32.27 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.8 |
| coop:coop13_freehandoff:broadcast:prod | 3 | 13人/free | 80.00 | 10.38 | 0.00 | 0.00 | 10.38 | -0.77 | 16.27 | -10.38 / 6.66 | -30.77 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.8 |
| coop:coop13_freehandoff:broadcast:cheap | 3 | 13人/free | 80.00 | 10.38 | 0.00 | 0.00 | 10.38 | -0.77 | 16.27 | -10.38 / 6.66 | -30.77 | 1/2 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.7 |
| coop:single80:paid:prod | 3 | 1人/paid | 80.00 | 2,047.40 | 0.00 | 3,000.00 | 5,047.40 | -4,994.69 | -4,994.69 | -4,994.69 / -4,994.69 | -5,076.62 | na | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.7 |
| coop:single80:paid:cheap | 3 | 1人/paid | 80.00 | 2,047.40 | 0.00 | 4.50 | 2,051.90 | -1,999.19 | -1,999.19 | -1,999.19 / -1,999.19 | -2,081.12 | na | 9.7269 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.0 |
| coop:coop4:paid:prod | 3 | 4人/paid | 80.00 | 22.92 | 4,500.00 | 7,500.00 | 12,022.92 | -953.77 | -953.77 | -11,970.96 / -11,970.96 | -1,034.90 | na | 9.7296 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.3 |
| coop:coop4:paid:cheap | 3 | 4人/paid | 80.00 | 22.92 | 6.00 | 9.00 | 37.92 | 44.73 | 44.73 | 14.04 / 14.04 | -36.40 | na | 9.7296 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.1 |
| coop:coop4_freehandoff:paid:prod | 3 | 4人/free | 80.00 | 22.92 | 0.00 | 7,500.00 | 7,522.92 | 46.23 | 46.23 | -7,470.96 / -7,470.96 | -34.90 | na | 9.7296 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.6 |
| coop:coop4_freehandoff:paid:cheap | 3 | 4人/free | 80.00 | 22.92 | 0.00 | 9.00 | 31.92 | 46.23 | 46.23 | 20.04 / 20.04 | -34.90 | na | 9.7296 | SELL=3,BUY=0,HOLD=0,NONE=0 | 1.5 |
| coop:coop13:paid:cheap | 3 | 13人/paid | 80.00 | 10.38 | 51.00 | 22.50 | 83.88 | 49.44 | 49.44 | -32.17 / -32.17 | -31.42 | na | 9.7305 | SELL=3,BUY=0,HOLD=0,NONE=0 | 2.0 |

| 合作组 | dist | promo | n | Δ联盟净额中位(vs 单人80) | 逐 seed Δ |
| --- | --- | --- | --- | --- | --- |
| coop4 | broadcast | prod | 3 | -2,475.52 | 20261218:-2476.31, 20261219:-2475.52, 20261220:-2475.52 |
| coop4_freehandoff | broadcast | prod | 3 | 2,024.48 | 20261218:+2023.69, 20261219:+2024.48, 20261220:+2024.48 |
| coop13 | broadcast | prod | 3 | -42,962.98 | 20261218:-42964.03, 20261219:-42962.98, 20261220:-42962.98 |
| coop13_freehandoff | broadcast | prod | 3 | 2,037.02 | 20261218:+2035.97, 20261219:+2037.02, 20261220:+2037.02 |
| coop4 | paid | prod | 3 | -6,976.27 | 20261218:-6976.27, 20261219:-6976.27, 20261220:-6976.28 |
| coop4 | paid | cheap | 3 | 2,013.23 | 20261218:+2013.23, 20261219:+2013.23, 20261220:+2013.22 |
| coop4_freehandoff | paid | prod | 3 | -2,476.27 | 20261218:-2476.27, 20261219:-2476.27, 20261220:-2476.28 |
| coop4_freehandoff | paid | cheap | 3 | 2,019.23 | 20261218:+2019.23, 20261219:+2019.23, 20261220:+2019.22 |
| coop13 | paid | cheap | 3 | 1,967.02 | 20261218:+1967.02, 20261219:+1967.02, 20261220:+1967.01 |

- 改写费：单人 80 单位 2,047.40；4×20 合计 22.92；13 人分 6–8 单位合计 10.38。合作把累计改写费降了约 99%。
- 交接/深度成本：生产默认（500/1.0）下 4 人链交接 3 次 = 1,000+1,500+2,000=4,500；13 人链 12 次 = 45,000；最终推广 depth4 每投递 2,500、depth13 每投递 7,000。广播口径下（无最终推广费）4 人链总费用 4,522.92、13 人链 45,010.38，而单人 80 广播仅 2,047.40；**生产推广默认下合作链总费用反而高于单人**（4 人：4,522.92 vs 2,047.40；13 人：45,010.38）。上轮测试口径 1.0/0.5 下 4 人广播链 28.92、13 人广播链 61.38，均远低于单人。
- 联盟净额（含全员费用；广播组看均值，受 40% 注意力 pass/fail 影响）：4 人广播/cheap 中位 -28.92 / 均值 -11.80；13 人广播/cheap 中位 -61.38 / 均值 -44.34；13 人免费交接广播/cheap 中位 -10.38 / 均值 6.66；4 人 paid/cheap 中位 14.04；4 人免费交接 paid/cheap 20.04；13 人 paid/cheap -32.17。
- **读法**：改写费上合作绝对划算（省 ~2,024）；但“合不合作”的净结果由推广深度/交接费决定。① 生产推广默认下，深度惩罚让 4/13 人链比单人更差，理性玩家不会为省改写费去拉长链；② 上轮测试口径 + 保证送达（paid cheap）下，4 人链联盟净额转正，10 人以上长链的交接+推广费仍超过当前盘口抽取（13 人链 paid/cheap 联盟净额仍负）；③ 免费交接（服务层敏感性；玩家 HTTP `/news/propagate` 需 spend>0）能让 13 人广播链勉强转正（均值），但依赖注意力通过与更高抽取。结论：**4 人左右、带保证送达的小合作在经济上成立；大规模“十三个人的谎言”需要更大盘口/更高抽取或更低的交接与推广深度成本，否则参与者的分成空间为负。**

### 4.6 多人查验与反证（16 单位假稿公开广播）

| group_key | n | t/查/反证 | 查验费 | 反证分发费(到达) | 防守方费用 | 攻击方费用 | 攻击者 vs_hold 中位 | 均值 | 假稿pass/fail | last | 假稿后动作 | 反证后动作 | wall s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| counter:fake_only:broadcast:prod | 5 | off/none/broadcast | 0.00 | 0.00 (pass 0/5) | 0.00 | 3.59 | -3.59 | 17.26 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=0 | 2.9 |
| counter:after_single_window_bcast:broadcast:prod | 5 | after/single_window/broadcast | 1.52 | 0.00 (pass 0/5) | 1.52 | 3.59 | -3.59 | 17.26 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=3 | 2.4 |
| counter:after_single_window_paid_prod:broadcast:prod | 5 | after/single_window/paid | 1.52 | 1,500.00 (pass 5/5) | 1,501.52 | 3.59 | -3.59 | 31.31 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=3,BUY=0,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 4.0 |
| counter:after_single_window_paid_cheap:broadcast:cheap | 5 | after/single_window/paid | 1.52 | 3.00 (pass 5/5) | 4.52 | 3.59 | -3.59 | 31.31 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=3,BUY=0,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 2.9 |
| counter:after_multi4_bcast:broadcast:prod | 5 | after/multi4/broadcast | 0.92 | 0.00 (pass 0/5) | 0.92 | 3.59 | -3.59 | 17.26 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=3 | 2.6 |
| counter:after_multi4_paid_prod:broadcast:prod | 5 | after/multi4/paid | 0.92 | 1,500.00 (pass 5/5) | 1,500.92 | 3.59 | -3.59 | 31.31 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=3,BUY=0,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 4.8 |
| counter:after_multi4_paid_cheap:broadcast:cheap | 5 | after/multi4/paid | 0.92 | 3.00 (pass 5/5) | 3.92 | 3.59 | -3.59 | 31.31 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=3,BUY=0,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 2.8 |
| counter:after_single_full_bcast:broadcast:prod | 5 | after/single_full/broadcast | 6.71 | 0.00 (pass 0/5) | 6.71 | 3.59 | -3.59 | 17.26 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | SELL=0,BUY=0,HOLD=0,NONE=3 | 2.5 |
| counter:after_single_full_paid_prod:broadcast:prod | 5 | after/single_full/paid | 6.71 | 1,500.00 (pass 5/5) | 1,506.71 | 3.59 | -3.59 | 31.31 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=3,BUY=0,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 2.8 |
| counter:after_single_full_paid_cheap:broadcast:cheap | 5 | after/single_full/paid | 6.71 | 3.00 (pass 5/5) | 9.71 | 3.59 | -3.59 | 31.31 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=3,BUY=0,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 3.0 |
| counter:before_bcast:broadcast:prod | 5 | before/none/broadcast | 0.00 | 0.00 (pass 2/5) | 0.00 | 3.59 | -3.59 | -16.01 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=0,BUY=3,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 2.6 |
| counter:before_paid_cheap:broadcast:cheap | 5 | before/none/paid | 0.00 | 3.00 (pass 5/5) | 3.00 | 3.59 | -3.59 | -27.59 | 2/3 | 9.9000 | SELL=3,BUY=0,HOLD=0,NONE=0 | 假稿pass:SELL=0,BUY=3,HOLD=0,NONE=0 / fail:SELL=0,BUY=3,HOLD=0,NONE=0 | 2.7 |

- 查验成本：16 单位单窗 1.52；4 人各查 4 单位合计 0.92；扫全 32 单位窗口 6.71。累计按 player 计，所以多人分摊查验显著便宜；但每人只看到自己窗口，拼出完整证据需额外协调（本实验由 inspector1 统一出反证稿，协调成本记为 0，属乐观上限）。

| 反制组 | 时点 | 反证 pass | n | Δ攻击者 vs_hold 均值(vs fake_only) | Δ中位 | 逐 seed Δ（同 seed 结果差；fake/反证注意力流可能不同） |
| --- | --- | --- | --- | --- | --- | --- |
| after_single_window_bcast | after | 0/5 | 5 | 0.00 | 0.00 | 20261218:+0.00, 20261219:+0.00, 20261220:+0.00, 20261221:+0.00, 20261222:+0.00 |
| after_single_window_paid_prod | after | 5/5 | 5 | 14.05 | 0.00 | 20261218:+37.07, 20261219:+0.00, 20261220:+0.00, 20261221:+33.20, 20261222:+0.00 |
| after_single_window_paid_cheap | after | 5/5 | 5 | 14.05 | 0.00 | 20261218:+37.07, 20261219:+0.00, 20261220:+0.00, 20261221:+33.20, 20261222:+0.00 |
| after_multi4_bcast | after | 0/5 | 5 | 0.00 | 0.00 | 20261218:+0.00, 20261219:+0.00, 20261220:+0.00, 20261221:+0.00, 20261222:+0.00 |
| after_multi4_paid_prod | after | 5/5 | 5 | 14.05 | 0.00 | 20261218:+37.07, 20261219:+0.00, 20261220:+0.00, 20261221:+33.20, 20261222:+0.00 |
| after_multi4_paid_cheap | after | 5/5 | 5 | 14.05 | 0.00 | 20261218:+37.07, 20261219:+0.00, 20261220:+0.00, 20261221:+33.20, 20261222:+0.00 |
| after_single_full_bcast | after | 0/5 | 5 | 0.00 | 0.00 | 20261218:+0.00, 20261219:+0.00, 20261220:+0.00, 20261221:+0.00, 20261222:+0.00 |
| after_single_full_paid_prod | after | 5/5 | 5 | 14.05 | 0.00 | 20261218:+37.07, 20261219:+0.00, 20261220:+0.00, 20261221:+33.20, 20261222:+0.00 |
| after_single_full_paid_cheap | after | 5/5 | 5 | 14.05 | 0.00 | 20261218:+37.07, 20261219:+0.00, 20261220:+0.00, 20261221:+33.20, 20261222:+0.00 |
| before_bcast | before | 2/5 | 5 | -33.27 | 0.00 | 20261218:-106.47, 20261219:+0.00, 20261220:+0.00, 20261221:-112.08, 20261222:+52.22 |
| before_paid_cheap | before | 5/5 | 5 | -44.85 | 0.00 | 20261218:-112.16, 20261219:+0.00, 20261220:+0.00, 20261221:-112.08, 20261222:+0.00 |

- 反证分发成本：付费广播按生产 500/投递，3 人 = 1,500；`after_*_paid_prod` 防守方总费用 1,501.52 vs 查验费仅 1.52——**反证的分发成本远高于查验本身**；免费公开广播（0 费）是更现实的防守渠道，但受 40% 注意力门槛（本 seed 集查后广播 0/5 通过，是覆盖缺口）。
- 因此“调查太便宜使假消息失效”在当前机制下**不成立**：查验很便宜（0.92–1.52），但查验结果不进入机器人可信规则、查后反证不追回交易且可能因措辞被误读；真正有效的是抢在假稿前触达的预驳。若产品希望“查验”成为有效反制，需要让可验证查验/签发证据影响读者置信度、并让反证/更正文本不因“未发现…暂停…”这类否定表述被关键词规则误判（待产品决定）。

## 5. 固定策略长期套利（同一房间 4 轮，新来源卡）

| 策略 | 样本 | 4 轮总净 中位 | 总净 均值 | 总费用 中位 | 总抽取(gross) 中位 | 首轮→末轮 净 | 广播通过 | 末轮 交易者/ bot 持仓 | 净>0 房间 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| broadcast_16char | 3 seeds × 4 轮 | -18.10 | -16.88 | 14.36 | 4,481.26 | -3.59 → -33.59 | 4/12 | 550 / 262 | 0/3 |
| broadcast_1char | 3 seeds × 4 轮 | -4.97 | -3.47 | 0.40 | 4,480.43 | -0.10 → -30.10 | 4/12 | 550 / 268 | 0/3 |
| paid_cheap_1char | 3 seeds × 4 轮 | 7.44 | 7.46 | 18.40 | 4,480.84 | 21.24 → -4.60 | 12/12 | 550 / 100 | 3/3 |

- 口径：`本轮净 = (交易者期末现金 + 持仓×末笔价) − (期初现金 + 期初持仓×末笔价)`，已含本轮改写/推广费，并给未买回的库存按末笔价计值；`总抽取(gross)` 只是卖出收入−买回成本，**未买回时会高估**（首轮 fail 的 1,485 是卖出 150 股库存，不是利润），故以净额为准。
- 机制：每轮新来源卡 → 累计费重置为 1 单位 0.10；每轮初撤销交易者与 LP 旧单、LP 重挂 300/300、做市商重报价；机器人持仓（inst 300，retail 各 100）被真实卖出消耗；每轮 `random.seed(seed*1000+round)` 决定广播注意力（`gate_expected` 记录在 `longrun.csv`）。
- `broadcast_16char`：各房间 4 轮净序列 — seed20261218: [-3.59, -3.59, 22.67, -33.59]; seed20261219: [-3.59, -3.59, -3.59, -3.59]; seed20261220: [-3.59, -3.59, 22.58, -33.59]。
- `broadcast_1char`：各房间 4 轮净序列 — seed20261218: [-0.1, -0.1, 25.33, -30.1]; seed20261219: [-0.1, -0.1, -0.1, -0.1]; seed20261220: [-0.1, -0.1, 25.25, -30.1]。
- `paid_cheap_1char`：各房间 4 轮净序列 — seed20261218: [21.23, -4.6, -4.6, -4.6]; seed20261219: [21.24, -4.6, -4.6, -4.6]; seed20261220: [21.32, -4.6, -4.6, -4.6]。
- **读法**：付费 cheap 口径唯一稳定为正（每房间约 +7.4 总计，来自第 1 轮 inst 300 股被卖出后的买回价差 +21；第 2–4 轮 inst 已无持仓、散户流量被 LP 买盘吸收，交易者买不回，净 ≈ −4.6/轮）。广播口径 1 字约 −0.4 ~ −5.0（多数轮 fail 只亏 0.10；pass 轮先小赚后被 LP 吸收/库存未回补反亏），16 字 −14 ~ −18。**固定策略不是无上限提款机**：抽取受对手盘库存与 LP 深度约束，首轮后衰减；“每轮新来源卡重置累计费”确实便宜，但没有足够对手流量时无法变现。

### 5.1 逐轮明细（`longrun.csv` 节选：全部行见文件）

| 策略 | seed | 轮 | 注意力 | 本轮净 | 本轮抽取(gross) | 本轮费用 | 交易者持仓 | 交易者现金 | last | bot 总持仓 | 跟随动作 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| broadcast_1char | 20261218 | 1 | fail | -0.10 | 1,485.00 | 0.10 | 850 | 201,484.90 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261218 | 2 | fail | -0.10 | 1,485.00 | 0.10 | 700 | 202,969.80 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261218 | 3 | pass | 25.33 | 25.43 | 0.10 | 700 | 202,995.13 | 9.7322 | 300 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| broadcast_1char | 20261218 | 4 | pass | -30.10 | 1,485.00 | 0.10 | 550 | 204,480.03 | 10.1000 | 247 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| broadcast_1char | 20261219 | 1 | fail | -0.10 | 1,485.00 | 0.10 | 850 | 201,484.90 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261219 | 2 | fail | -0.10 | 1,485.00 | 0.10 | 700 | 202,969.80 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261219 | 3 | fail | -0.10 | 1,485.00 | 0.10 | 550 | 204,454.70 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261219 | 4 | fail | -0.10 | 1,485.00 | 0.10 | 400 | 205,939.60 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261220 | 1 | fail | -0.10 | 1,485.00 | 0.10 | 850 | 201,484.90 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261220 | 2 | fail | -0.10 | 1,485.00 | 0.10 | 700 | 202,969.80 | 9.9000 | 600 | SELL=0,BUY=0,HOLD=0,NONE=3 |
| broadcast_1char | 20261220 | 3 | pass | 25.25 | 25.35 | 0.10 | 700 | 202,995.05 | 9.7322 | 300 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| broadcast_1char | 20261220 | 4 | pass | -30.10 | 1,485.00 | 0.10 | 550 | 204,479.95 | 10.1000 | 268 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| paid_cheap_1char | 20261218 | 1 | pass | 21.23 | 25.83 | 4.60 | 1,000 | 200,021.23 | 9.7322 | 300 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| paid_cheap_1char | 20261218 | 2 | pass | -4.60 | 1,485.00 | 4.60 | 850 | 201,501.63 | 9.9000 | 181 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| paid_cheap_1char | 20261218 | 3 | pass | -4.60 | 1,485.00 | 4.60 | 700 | 202,982.03 | 9.9000 | 103 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| paid_cheap_1char | 20261218 | 4 | pass | -4.60 | 1,485.00 | 4.60 | 550 | 204,462.43 | 9.9000 | 100 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| paid_cheap_1char | 20261219 | 1 | pass | 21.24 | 25.84 | 4.60 | 1,000 | 200,021.24 | 9.7322 | 300 | SELL=3,BUY=0,HOLD=0,NONE=0 |
| paid_cheap_1char | 20261219 | 2 | pass | -4.60 | 1,485.00 | 4.60 | 850 | 201,501.64 | 9.9000 | 192 | SELL=3,BUY=0,HOLD=0,NONE=0 |

## 6. 性能验证（真实 SQLite 房间；单进程，本机环境）

| case | scale | metric | value | unit | count | note |
| --- | --- | --- | --- | --- | --- | --- |
| broadcast_fanout | 100 | broadcast_ms | 259.528 | ms | 115 | broadcast_variant_once to all 115 news users; no bot reaction |
| broadcast_fanout | 100 | broadcast_per_recipient_ms | 2.257 | ms | 115 |  |
| sequential_deliver | 100 | deliver_ms | 222.190 | ms | 100 | N sequential deliver_variant writes (no reaction) |
| sequential_deliver | 100 | deliver_per_recipient_ms | 2.222 | ms | 100 |  |
| broadcast_fanout | 300 | broadcast_ms | 717.968 | ms | 315 | broadcast_variant_once to all 315 news users; no bot reaction |
| broadcast_fanout | 300 | broadcast_per_recipient_ms | 2.279 | ms | 315 |  |
| sequential_deliver | 300 | deliver_ms | 718.996 | ms | 300 | N sequential deliver_variant writes (no reaction) |
| sequential_deliver | 300 | deliver_per_recipient_ms | 2.397 | ms | 300 |  |
| long_chain | 30 | chain_build_ms | 176.468 | ms | 30 | quote+commit per 1-char step; total fee=1.59 |
| long_chain | 30 | chain_build_per_step_ms | 5.882 | ms | 30 |  |
| long_chain | 30 | version_chain_read_ms | 17.016 | ms | 1 | chain entries=31 |
| deep_inspect | 30 | inspect_recent_ms | 9.446 | ms | 1 | layer=1 window=(38,8) units=8 fee=0.53 changed=True |
| deep_inspect | 30 | inspect_recent_fee | 0.530 | cash | 8 | window=(38,8) |
| deep_inspect | 30 | inspect_oldest_ms | 16.410 | ms | 1 | layer=30 window=(16,8) units=8 fee=0.53 changed=True |
| deep_inspect | 30 | inspect_oldest_fee | 0.530 | cash | 8 | window=(16,8) |
| long_chain | 60 | chain_build_ms | 366.595 | ms | 60 | quote+commit per 1-char step; total fee=27.68 |
| long_chain | 60 | chain_build_per_step_ms | 6.110 | ms | 60 |  |
| long_chain | 60 | version_chain_read_ms | 41.877 | ms | 1 | chain entries=61 |
| deep_inspect | 60 | inspect_recent_ms | 11.895 | ms | 1 | layer=1 window=(68,8) units=8 fee=0.53 changed=True |
| deep_inspect | 60 | inspect_recent_fee | 0.530 | cash | 8 | window=(68,8) |
| deep_inspect | 60 | inspect_oldest_ms | 126.253 | ms | 1 | layer=60 window=(16,8) units=8 fee=0.53 changed=True |
| deep_inspect | 60 | inspect_oldest_fee | 0.530 | cash | 8 | window=(16,8) |
| long_chain | 80 | chain_build_ms | 861.025 | ms | 80 | quote+commit per 1-char step; total fee=186.22 |
| long_chain | 80 | chain_build_per_step_ms | 10.763 | ms | 80 |  |
| long_chain | 80 | version_chain_read_ms | 249.489 | ms | 1 | chain entries=81 |
| deep_inspect | 80 | inspect_recent_ms | 22.009 | ms | 1 | layer=1 window=(88,8) units=8 fee=0.53 changed=True |
| deep_inspect | 80 | inspect_recent_fee | 0.530 | cash | 8 | window=(88,8) |
| deep_inspect | 80 | inspect_oldest_ms | 251.255 | ms | 1 | layer=80 window=(16,8) units=8 fee=0.53 changed=True |
| deep_inspect | 80 | inspect_oldest_fee | 0.530 | cash | 8 | window=(16,8) |
| concurrent_edits | 6 | elapsed_ms | 192.024 | ms | 6 | ok=6 errors=0 sample_errors=[] |
| concurrent_edits | 6 | total_fee | 0.600 | cash | 6 |  |
| concurrent_inspections | 6 | elapsed_ms | 111.242 | ms | 6 | ok=6 errors=0 sample_errors=[] |
| concurrent_inspections | 6 | total_fee | 0.600 | cash | 6 |  |
| multi_room_isolation | 3 | elapsed_ms | 93.877 | ms | 3 | ok=3 errors=0 each_room_progress_fresh=True tuples=[('ok', 0, 1, 0, 4, 0.1, 0.23), ('ok', 0, 1, 0, 4, 0.1, 0.23), ('ok', 0, 1, 0, 4, 0.1, 0.23)] |
| multi_room_isolation | 3 | total_fee | 0.990 | cash | 3 |  |
| restart_reconnect | 1 | reopen_ms | 89.391 | ms | 1 | close_connection + RoomEngine.initialize_db |
| restart_reconnect | 1 | quote_after_restart_ok | 1.000 | bool | 1 | units_before=1 units_after=2 fee=0.11 |
| restart_reconnect | 1 | progress_persisted_after_restart | 1.000 | bool | 1 | second edit units_before=1 (fresh would be 0) |
| restart_reconnect | 1 | inspection_replay_after_restart | 0.000 | cash | 0 | replayed=True units_before=4 units_after=4 (existing purchase should be free) |
| restart_reconnect | 1 | inspection_cumulative_after_restart | 0.140 | cash | 2 | units_before=4 units_after=6 fee=0.14 (cumulative coverage persisted) |
| ledger_consistency | 1 | elapsed_ms | 1,210.623 | ms | 1 | chain40 + 10 inspections + 3 promotions |
| ledger_consistency | 1 | ledger_mismatch_accounts | 0.000 | count | 9 | mismatches=[] |
| ledger_consistency | 1 | cash_delta_plus_fees | 0.000 | cash | 9 | sum cash delta=-234.42; fees=234.42 |
| ledger_consistency | 1 | position_drift | 0.000 | shares | 9 | initial=5900.0 final=5900.0 |
| ledger_consistency | 1 | ledger_entries | 57.000 | count | 57 |  |
| ledger_consistency | 1 | trades | 1.000 | count | 1 |  |
| ledger_consistency | 1 | room_db_kb | 1,452.000 | kb | 1 |  |
| ledger_consistency | 1 | mutation_units | 40.000 | units | 40 | mutation_fee=44.26 |
| ledger_consistency | 1 | inspection_units | 30.000 | units | 10 | inspect_fee=5.66 |
| many_bots_reaction | 20 | promote_and_react_ms | 712.607 | ms | 20 | paid promotion cheap 1.0/0.5; delivered=20 |
| many_bots_reaction | 20 | per_bot_ms | 35.630 | ms | 20 | orders=20 bot_sell_trades=13 |
| many_bots_reaction | 20 | bot_orders | 20.000 | count | 20 |  |
| many_bots_reaction | 20 | room_db_kb | 1,376.000 | kb | 1 |  |
| many_bots_reaction | 50 | promote_and_react_ms | 5,067.693 | ms | 50 | paid promotion cheap 1.0/0.5; delivered=50 |
| many_bots_reaction | 50 | per_bot_ms | 101.354 | ms | 50 | orders=50 bot_sell_trades=13 |
| many_bots_reaction | 50 | bot_orders | 50.000 | count | 50 |  |
| many_bots_reaction | 50 | room_db_kb | 1,644.000 | kb | 1 |  |
| many_bots_reaction | 100 | promote_and_react_ms | 7,702.747 | ms | 100 | paid promotion cheap 1.0/0.5; delivered=100 |
| many_bots_reaction | 100 | per_bot_ms | 77.027 | ms | 100 | orders=100 bot_sell_trades=12 |
| many_bots_reaction | 100 | bot_orders | 100.000 | count | 100 |  |
| many_bots_reaction | 100 | room_db_kb | 2,160.000 | kb | 1 |  |

- 覆盖：长时新闻传播（广播 fan-out 与逐人投递）、长版本链 + 深链补丁查验（30/60/80 层）、多玩家并发改写/查验（线程并发、真实 SQLite WAL+busy_timeout）、多房间隔离（同 actor 同卡 id 在 2–3 房间并发，验证累计进度互不串）、重启/重连（关连接+`RoomEngine.initialize_db` 后报价仍可提交、进度/覆盖保留、已购查验重放免费）、长局账本一致（40 步链+10 次查验+3 次推广；逐账户账本和=现金差、持仓守恒）、大量机器人接收（20/50/100 bot 真实投递+反应）。
- 解释边界：本机单进程、无其它负载；不是跨进程/多 worker/崩溃恢复压测；数字用于回归对比与数量级判断，不作绝对 SLA。

## 7. 推荐（保留 / 调整）与不确定性

### 7.1 改写 / 查验倍率：建议保留设计 24 提议值（0.10/1.10、0.05/1.08）作为首轮默认

- 与设计 24 表 26/26 一致；1% 现金可改 65/79/96 单位与设计一致。
- 1 单位 0.10、16 单位 3.59 对三阶级都极低门槛，普通玩家可参与；长稿 80 单位 2,047.40 对 WORKING 是 4.1% 现金、对 ELITE 0.2%，仍可负担但已高于单次真实抽取（约 50–100）。
- 1.08 与 1.12 的差别主要在 40+ 单位（80 单位：1.08 = 588.69 vs 1.10 = 2,047.40 vs 1.12 = 7,214.57）；而样局里 71/80 单位并未带来比 1/16 单位更高的抽取（1 单位 pass 时 `vs_hold` ≈ 50.4、16 单位 48.57；71/80 单位即使广播也负，paid 更负）——加长只增加费用。故 1.10 已能抑制“越长越赚”；1.12 更严、更排斥长稿；1.08 对 80 单位仍收 588.69，已远高于一次抽取，约束也够但给长稿留的余地更大。**保留 1.10 是当前证据下的稳健选择；若产品希望鼓励“长稿协作”，可考虑 1.08，但需同时解决推广深度惩罚。**
- 查验 0.05/1.08：16 单位单窗 1.52、4 人各查 4 单位 0.92、扫全 32 单位 6.71，远低于同规模改写 3.59（长稿 80 单位查验 294.35 vs 改写 2,047.40）。调查便宜本身不是问题（多人可查），问题是“查了没有制度性后果”。**保留 0.05/1.08；暂不建议加价**（加价只会让普通玩家更少查验，不解决反证可信度）。

### 7.2 推广默认价：建议产品评估回调（当前 500/1.0 与费率/盘口不在同一量级）

- 实测盈亏平衡每投递价（`gross_gain = trader_vs_hold + trader_fees`，扣改写/交接费后 ÷ 实际投递数）：3 bot **16.87**、7 bot **7.47**、13 bot **4.22**；300 股/高流动性/1 单位。深度/大盘口（LP 1000、持仓 1000）最好情形约 56.10/投递；80 单位长稿为负（-664.92）。生产默认 depth1 = **1,000/投递**（3 人 3,000），是 3-bot 平衡点的 ~60 倍、深度大盘口最好情形的 ~15–20 倍 → 付费定向推广在当前盘口/机器人规模下几乎不可回收。
- 建议回调方向（待产品决定，本轮未改）：若要让付费推广成为可行选项，depth1 每投递价应在实测平衡点同量级或以下（3 bot 约 ≤15、7 bot 约 ≤7、13 bot 约 ≤4；考虑抽取波动与风险溢价，可先取 **2–10/投递** 区间并随投递量递减），或按“实际送达/反应”计费；同时把 `MUTATION_MULT` 从 1.0 降到 0–0.5——当前 1.0 让 4 人合作链最终推广从 3,000 变 7,500（另加交接 4,500），直接惩罚合作。
- 如果维持 500/1.0，理性玩家会改用免费公开广播（或只做 1 单位 + 免费广播），付费推广只在“必须定向/必须保证注意力”时使用；当前数据下付费推广几乎不会出现（全为负），等价于事实上禁用该渠道。

### 7.3 公开广播边界：建议产品明确“作者可免费广播自己的改子”是否为本意

- 代码 `can_publicly_disclose_variant` 允许版本作者/根卡所有者/已公开版本/可信系统广播；玩家改写子版本后即成为该版本作者，可免费公开广播。实验中免费广播是**生产推广默认下唯一正期望的 1 字假稿渠道**：广播均值 +20.10（5 seed 中 pass 2 / fail 3；pass 中位 +50.41、fail 中位 -0.10）vs 生产付费推广 -2,949.15；1/16 单位广播的期望均为正。若希望“传播/推广”成为真实成本，需要限制“改写子版本免费广播”（如仅根版本/所有者可广播，或广播也计费/降注意力），否则改写费 0.10 + 广播 0 构成低成本造谣通道。**待产品决定。**

### 7.4 调查与反证：建议把“可核验查验”接入读者规则，而非仅靠加价

- 数据：多人查验成本极低（4 人查 16 单位 0.92、单窗 1.52）；但① 查后广播反证本 seed 集 0/5 通过注意力，攻击者不变；② 查后付费反证在假稿通过注意力时因措辞含“暂停”被关键词规则再次读成利空，攻击者 `vs_hold` 由 48.57/48.49 升到 85.64/81.69（反噬）；③ 预驳才有效：免费广播预驳均值 −16.01，保证送达预驳 −27.59，均低于 fake_only 的 +17.26，且付费预驳 5/5 非正。
- 建议（待产品决定）：① 读者规则对带可验证签发/查验回执的反证给予更高可信度，并显式处理“主张冲突/已核验”标记；② 修正廉价规则对否定表述（“未发现暂停…”）的关键词误判，或让反证/更正走不同的可信度规则；③ 明确“事后追偿/责任结算”是否进入合约层（E 组场景）；④ 反证/更正传播费用与普通推广区分。在这些机制到位前，不建议通过提高查验费来“平衡”。

### 7.5 其他待产品决定 / 未建模项

- **交易手续费为 0**：本轮撮合不收交易费；“交易费用吞噬信息价值”只能就改写/推广/查验费回答，无法测交易税/滑点。若未来加交易费，前跑收益会进一步下降（每笔卖出+买回按费率扣减）。
- **无做空/杠杆**：坏消息策略只能“先卖持有仓位再买回”，持仓 0 或低持仓玩家无法从坏消息前跑获利；好消息拉抬（先买后卖）未在本实验覆盖（D 组/后续可测）。
- **机器人规则简单且共享引擎**：单 cult 高是结构性结果（同一 TTL/极性/聚类规则）；没有学习、没有独立信念差异。反向者 1 个、权重固定。真实玩家/更多异质 bot 会改变单 cult 与抽取量级。
- **场景初始仓位/机器人账户不是真实 caste 抽签**：bot 账户是固定场景状态；玩家只给“caste 现金 + 指定持仓”。真实房间入局抽签/仓位分布需 B 组入局规则落地后再校准。
- **单进程性能**：未覆盖跨进程/多 worker、崩溃恢复；SQLite WAL+busy_timeout 下并发写可串行，但高并发（>6 写者）未压测。
- **多来源/同源边界**：3 张独立卡可叠加；同卡多根版本在已知缺陷（发行者免费新增根版本）与 B2 边界规则落地后需复测。
- **当前工作树依赖**：实验运行在 claim-billing 新默认费率已落盘的工作树；若产品代码后续再改 pricing/promotion 默认，需重跑本工具并替换 `results.json`。有效费率已逐行记录，重跑可校验。

## 8. 限制与复算

- 隔离：每次运行新建临时房间（`WorldEnv` 临时根）；真实库 `backend/data`、`global_studio.db` 前后指纹一致（`results.json` `meta.real_db_before/after`）；无网络、无付费模型（`_llm_decide_from_news` 置为抛错桩，若被调用会失败）。
- 真实入口：改写/查验/推广/广播/机器人/做市商/撮合/账本均为生产服务；HTTP 鉴权边界由 A/B/D/E 组测试覆盖，本工具不替代 HTTP 安全验收。
- 复算：`E:\CondaEnvs\ifrontier\python.exe backend\tools\intelligence_balance_experiment.py --profile full --out 验收记录/情报费率与多人经济样局/experiments`；仅重生成报告加 `--from-json <results.json>`；定向测试 `pytest backend/tests/test_intelligence_balance_experiments.py -q`（沙箱：`pytest-tmp-check\run-pytest.cmd ...`）。
- 数据文件：`results.json`（含全部行与 meta：时间、有效费率、种子、真实库指纹）、`scenarios.csv`（`row_key` 可引用）、`scenario_summary.csv`、`rate_curves.csv`、`affordability.csv`、`value_thresholds.csv`、`design24_gold_check.csv`、`longrun.csv`、`perf.csv`、`费率与样局结果表.md`。
