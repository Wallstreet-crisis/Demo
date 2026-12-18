# 场景 D：三人成虎接力改写同一文件

## 目的

甲、乙、丙围绕同一独立源文件接力改写：

- 费用按“玩家 × 独立源文件 × 操作类型”的累计实际可见改动字数计算；甲回来继续累计，
  不因换分支/版本/转卖/秘书/付款账户重置；
- 改回原文仍留版本痕迹且不重置进度；
- 免费看是否改写/层数/可见主张；补丁查验分层、按窗口计费、已购免费；
- 未授权不能读取隐藏父稿/旧文/作者；拥有根卡不自动打开整条链；
- 机器人只读可见文本/公开主张，不被 hidden truth/risk_roll 控向，同源转发不叠加成独立证人。

## 实跑观察

### 计费（p=1, r=2，整数分）

- 甲：`尚未`→`已经`（2 字）→ F(2)=3.00。
- 乙：同一根文件、自己的进度：`报告`→`警报`（2 字）→ F(2)=3.00（独立进度从 0 起）。
- 甲回来：`已经`→`尚未`（2 字）；甲进度 2→4 → F(4)-F(2)=15-3=12.00。
- 合计甲付 15.00、乙付 3.00、总 18.00（与设计 22 表 3+3+12 一致）。
- 版本链 root→child1→child2→child3，depth=3、4 个版本；原文/原作者不动；child3 文本回到
  “尚未…警报”，但 child2 与每层 patch trace 保留。
- 其他：拆单/换分支/换版本/转卖买回/换账户/秘书字段不刷新；不同独立卡各自从 0；
  预算低于报价拒绝且不消费报价/不进步；过期/改字/进度变化 409 重报；同键重放 0 重复；
  并发两旧报价仅 1 成功、1 版、1 扣款；失败回滚不进步；同一玩家 3 次 1 字与 1 次 3 字均收 7 分；
  p=0 关费仍计单位、r=1 线性、r=2 指数、n=64 大整数精确。

### 权限与版本链

- 甲可读整链并免费看到 3 层 diff；乙仅收 child1/child2，链中 root 隐藏为
  `{hidden:true, depth:0}`、不泄露作者/文本/改动数；child3 对乙读/改/查均 404，
  与不存在同文案。
- 丙只收 child3，免费知 depth=3/改写本/层数，祖先全隐藏；拥有根卡不自动打开 child 链；
  转卖买回后 Bob 可读/改 root，但读 child 404；所有权转移不建版本、不增深度。
- 免费状态：服务层 inbox 与 `/news/mutations/versions/{id}`、`/versions/{id}/chain` 返回
  `is_rewritten/rewrite_layers/issuance/visible_claim/claim_text`。

### 补丁查验

- 窗口按当前可见稿字素；`报告→警报` 的 `[8,2)` 首购 3.00，精确复看 0 且 `replayed=true`；
  重叠 `[7,3)` 只计 1 新字 4.00；往下层 `[2,2)` 新调查 2 字 24.00，总共 31.00；
  改回链三层 3+12+48=63.00=F(6)。
- 兄弟都可读时免费直比且不写覆盖/进度；未授权/不存在统一 404；
  长删除 40 字窗口限制只揭示窗口内 4 字（`truncated=true`），单次不能恢复整段。

### 机器人 truth 隔离

- 同文异真：两卡可见文本/作者/kind 相同、hidden truth 一 UP 一 DOWN，实际传给
  `run_commonbot_for_earnings` 的 `news_text/kind/strategy_signal` 一致；捕获 JSON 无
  truth/risk_roll/secret；`get_variant_context`/inbox 无 truth/risk 字段。
- 同真异文：同卡 hidden truth 固定 UP；root“主干未断”→真实决策 BUY；改稿“主干已断”→SELL；
  insider cohort 同样 SELL；中性文本 + 可见主张 `impact_map=DOWN`→SELL；`risk_roll` 不能翻转。
- 同源十转：1 cluster、`independent_sources=1`、`corroboration=1/3`；两张独立卡 →2 clusters、
  `independent_sources=2`、`corroboration=2/3`；同卡先“未断”后“已断”→同 cluster、
  `independent_sources=0`、conflict>0.8、净偏差被抵消。
- 复制文本：Bob 手抄同文新建自己的卡 → evidence `source_class=PUBLIC_REPORT`（官方原件为
  `FORMAL_ANNOUNCEMENT`）、不同 source_group、无原卡 tags/ownership；Alice 对副本
  hold/resale=false，Bob 对私稿原件 UNAUTHORIZED。

## 结果

新 3 文件 **34 passed / 27.34s**；旧 4 文件 **23 passed / 27.72s**；机器人/情报旧回归合计通过
（18 passed/9.13s、45 passed/30.07s）；合并 **75 passed / 56.37s**。

## 残余

1. 旧 `news_evidence` 仍把“卡主”视为任意 variant 可读，且 `_source_class` 仅按 card
   kind/tags+broadcast 判 `FORMAL_ANNOUNCEMENT`；改稿可能呈现正式公告外观。需证据 owner
   对齐：读权限按 variant 作者/投递/广播，root 才看卡主/出版者；正式公告按签发范围。
2. 旧 `/news/inbox` 响应模型仍只回旧字段；服务层已有免费改写状态，新版本/链路由已提供。
   若前端要在旧 inbox 显示“改写本·N 层”，可在 `NewsInboxResponseItem` 加可选字段。
3. 查验首轮只做可见字素窗口+层，未做段落/句段定位；深层接缝用 ±1 邻域扩窗；
   跨语言费率/译文对照留待产品。
4. 默认费率 p=1,r=2 是演示实验值，待产品定率；`spend_cash=0` 按预算 0 处理；
   系统自动新闻未附 visible claim（按可见文本极性+kind 判断）。
