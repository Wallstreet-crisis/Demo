# 设计 20-22 综合验收记录

本轮覆盖设计 20/21/22 指定的后端基础：

1. 世界模板/剧情生命周期（版本包、相对时间、房间快照、旧房认领、热改隔离）。
2. 认证局部失败与合约执行（系统失败不伪装成正常否定，不误付；重试幂等）。
3. 世界剧情实例、企业破产后的剧情守卫。
4. 统一情报投递边界（私投、定向推广、公开广播、候补/流拍、四时间、幂等）。
5. 黑市服务端报价与库存、可转移/一次消费的干预权、复制文本不附权。
6. 情报改写累计指数计费、免费改写状态、补丁查验、版本链权限、机器人 truth 隔离。
7. 强制测试数据库隔离（旧的默认库误清空事故的工程修复）。

所有场景均在隔离的临时房间/临时数据库运行；未使用真实在线模型、真实浏览器或默认存档。

> **后续更新（2026-12-18）**：本目录记录设计 20–22 当时阶段。后续“信息经济闭环与真实市场反应”轮次已修改部分行为（版本级读取/正式签发、旧 `/news` 路由收紧、可见主张计费、世界战争真实动作、系统牌引导与真实市场反应、旧推广/广播统一投递等），并新增两个综合场景。请对照 [信息经济闭环与真实市场反应](../信息经济闭环与真实市场反应/README.md) 与旧记录中的“本轮后续更新”说明；旧测试与旧场景仍保留并回归。

## 场景与记录

| 记录 | 覆盖 | 自动化证据 | 结果 |
|---|---|---|---|
| [A-world-template-lifecycle.md](A-world-template-lifecycle.md) | 同一模板两次导入两个房间、相对时基、预写候选、分支、停房/重启、热改隔离、模板版本固定、旧房认领 | `test_world_template_package.py`、`test_world_template_room.py`、`test_world_template_sample_a.py`、`test_world_template_api.py`、旧包/场景 4 文件 | PASS（组合 28 passed / 42.07s） |
| [B-bankrupt-issuer-plot.md](B-bankrupt-issuer-plot.md) | 企业破产后原定利好/普通经营剧情不误发；失败替代指向真实清算事实；旧闻/追责/清算/替代/无关企业照发；反向改稿不冒充成功广播 | `test_world_plot_bankruptcy.py`、`test_world_plot_instances.py` | PASS（见 D 批次 19 passed / 25.49s） |
| [C-world-war-intelligence.md](C-world-war-intelligence.md) | 世界大战牌两次独立实例、购买/囤积/转卖/销毁/激活/单次消费/重复请求/复制文本不附权、库存与历史、并发超卖 | `test_intelligence_inventory_rights.py`、`test_news_market_quotes_purchase.py`、`test_news_market_delivery_semantics.py`、`test_news_market_legacy_adapter.py` | PASS（28 passed / 31.72s；旧受影响的 8 文件 66 passed / 67.07s） |
| [D-three-men-tiger.md](D-three-men-tiger.md) | 三人成虎甲乙丙接力改同文件、个人累计指数收费、甲再改继续累计、版本链/补丁痕迹/改回原文留痕、转卖/秘书不刷新进度、查验分层、机器人 truth 隔离 | `test_news_mutation_billing.py`、`test_news_patch_inspection.py`、`test_robot_truth_boundary.py` | PASS（34 passed / 27.34s；旧 4 文件迁移 23 passed / 27.72s） |
| [E-shark-cable.md](E-shark-cable.md) | 施工真实原因→维修工单→部分材料→改稿“鲨鱼”→独立反证→公开公告；原稿/改稿/传播/调查/实际历史分开；机器人只读可见信息 | `test_shark_cable_acceptance.py`（新增综合场景）、`test_intelligence_delivery.py`（工单/部分/广播、四时间、幂等） | PASS（综合 1 passed / 4.33s；投递 6 项含其中） |

## 逐项完成说明

### P0.1 测试数据库强制隔离

- 旧的 `test_contracts.py`、`test_room_isolation.py`、`test_contract_atomic.py` 曾直接操作真实默认库
  `backend/data/ledger.db` / 默认房间。本轮新增 `tests/conftest.py`、`db_isolation_support.py`、
  `db_isolation_guard.py`、`db_isolation_snapshot.py`：
  - 每个测试进程使用独立临时根；每测试从 session 基线复制全新房间/全局库；
  - 重定向 `IF_ROOM_DATA_ROOT`、`IF_GLOBAL_STUDIO_DB`、`db._get_db_path`、`room_meta`、全局新闻连接；
  - 审计钩子拦截真实 `backend/data`、`backend/global_studio.db`、根 `global_studio.db` 的写入/删除/建连；
  - 每测试后与会话首尾校验真实库文件大小/mtime/目录集合/主库 SHA-256/表集合/行数；篡改会使 pytest 失败并保留临时根。
- 旧危险测试迁移：`test_contracts.py` 在 reset 前断言路径位于隔离根；`test_contract_atomic.py`
  改为对隔离根的 `rmtree` 断言；`test_room_isolation.py` 增加隔离断言与房间账本隔离用例。
- 证明：`test_db_isolation.py` **16 passed, 1 skipped / 108.58s**（并行两进程、`os._exit`、
  `KeyboardInterrupt`、故意失败、基线初始化失败退出码 3、teardown 篡改检测、audit 拦截、
  env 覆盖、清理无残留）；旧危险三文件组合子进程 3 passed；旧 `test_contracts.py + test_room_isolation.py`
  **19 passed / 10.02s**，真实库 mtime 未变。
- 局限：本机实际开发默认库在本轮开始前已因旧测试被改动，证据与全量记录见
  [P0_1 数据库保护与恢复可行性](#p01-数据库保护与恢复可行性) 与升级记录。

### P0.2 事务状态残留

- `infra/sqlite/db.py` 修复 `transaction()`：`BEGIN IMMEDIATE` 失败、提交/回滚异常、嵌套事务
  savepoint、回滚失败关闭损坏连接；连接状态在异常路径不残留，后续连接可恢复。
- 证据：`test_transaction_state.py` **6 passed**；与 `test_room_write_concurrency.py`、
  `test_room_schema_transactions.py` 等共 38 passed / 9.11s。
- 本阶段提交：`b74307c`。

### P0.3 认证局部失败与合约执行

- 复现三类误付：adapter 重试窗口 FAILED 被当 `NOT_FOUND`、单案 tick 异常仍按旧结论付款、
  review FAILED 对跟随更正版按旧 `FOUND` 付款。
- 实现：复用 `attestation_decisions` 合成 `failure:*` 标记；`binding_dependency_deferred` 按
  case/claim/period/challenge 精确判定；`evaluate_ref` 抛内部 pending；`run_rules` 对依赖规则
  不转账、不增 runs、不置 DEFAULTED/SETTLED；局部失败整批继续、整体 cycle 失败只跳过认证依赖合约；
  手工触发不写逐 tick 事件（写 evaluated=False 暂缓回执），调度只统计；固定历史版本与无关规则不误伤。
- 证据：故障注入 3 项红→绿；新测 **10 passed / 9.19s**；后续结构/查询优化后 P7 指定
  5 项 + 完整性能文件 + 认证回归 **55 passed / 48.23s**；房间/生命周期 9 passed / 74.06s；
  额外认证兼容 9 passed / 29.15s。
- 残余：正常未到期/NOT_FOUND/INSUFFICIENT_MATERIAL/DEFAULT_PASS 仍按既有合同语义；
  `last_attestation_stats.ok` 改为“干净完成”，外部监控需看 `cycle_failed`；整体 cycle 失败时
  保守暂缓全部认证依赖合约（含固定历史版），局部失败才对固定历史豁免。

### P1.1 剧情模板生命周期

- v2 世界包（兼容 v1）：局部 ID 整体 `uuid5(scenario, local_id)` 重映射；预写候选只入
  `world_card_variants`，不写 room `news`；房间快照首次启动以房间时钟解析相对时基并持久化，
  重启不重算；同包同场景 hash 幂等、不同 replace；旧房认领；模板不可变版本。
- 证据：新测 4 文件 **20 passed**；旧 4 文件 8 passed；最终组合 **28 passed / 42.07s**。
- 残余：旧默认 scenario 已在库中的绝对时间不会自动改写；旧房首次认领时商店/背景只能从全局
  scenario 读一次；预写候选文本目前只作候选，不参与 `news_tick` 主卡触发；`/world-studio`
  已加入 admin 前缀。

### P1.2 世界剧情与真实历史

- 轻量剧情实例/排他组；破产企业无显式条件的 EARNINGS/普通经营节点阻断并可按 `failure_outcome`
  替代；成功/广播/发生/发布四态分离；反向改稿不等于成功版本。
- 证据：`test_world_plot_instances.py` 8 项、`test_world_plot_bankruptcy.py` 5 项通过。
- 残余：未新增通用 DSL 原语；宏观“全标的 EXITED”规则未改；旧 `card_was_broadcast` 兼容字段保留。

### P1.3 情报投递边界

- 声明式 `delivery_plan`：私投/定向推广/公开广播统一走计划步骤；真实/有效/公开时间、
  候补/流拍原因、配额/排除/延迟/依赖/压制/中止、失败替代、观察者视图；`NewsTickEngine.tick` 后推进；
  重启/重试幂等；只读 `/world/delivery/*` 路由。
- 证据：`test_intelligence_delivery.py` 6 项、D 批次合计 **19 passed / 25.49s**；
  旧世界/剧情/公司/新闻回归 **89 passed / 67.13s**。
- 残余：旧 `/news/propagate`、`/news/broadcast` 与旧商店广播仍保留原调用路径（读侧可用
  `observer_can_read_variant`/投递表审计），未全部改造成单步 plan；OMEN/公司披露仍走各自幂等 marker。

### P1.4 / P1.5 黑市报价与情报库存

- 服务端 offer/货架项/库存/买家范围/有效期/内容快照；同 kind 异价异内容用 `offer_id`/
  `shelf_item_id` 锁定，请求 `price_cash` 仅为预算；改价旧报价失效；原子扣款/建卡/实例/交付；
  并发超卖与同键重放；MANUAL 未激活无正文，激活发服务端文本与一次性干预权；两个实例各自凭证；
  转卖钱货权同事务、转卖后原持有人保留历史但失独占/权限；销毁/消费存根；超过 50 条收件窗口仍可查库存；
  复制正文不产生实例/凭证；旧 `/news/store/*` 路由已薄适配到新服务。
- 证据：新测 **28 passed / 31.72s**；旧受影响 8 文件 66 passed / 67.07s；旧路由迁移后
  `test_news_store_purchase`(8)+`test_scenario_store_integration`(1)+`test_store_chain_tree`(2)
  **11 passed / 19.81s**。
- 残余：旧前端不传 `accept_auto_chain` 时旧 AUTO_CHAIN 购买返回 409（有意不静默扣款，前端需确认）；
  旧 `/news/ownership/grant` 用于市场卡可造共有人，市场卡应走 inventory transfer（转卖会拒绝多 owner）；
  核验/披露为库存回执，未写入 `news_evidence` 证据包；场景配置 rights 暂放 `chain_defaults`/显式 offer。

### P2 新闻改写、补丁查验、真相隔离

- 服务端可见差异（NFC/去零宽/CRLF 规范、字素编辑距离）；按“玩家+独立源文件+操作类型”累计
  指数计费，整数分，拆单/换分支/转卖/秘书不刷新；默认 p=1、r=2，可配置（`IF_NEWS_MUTATION_*`）；
  报价/过期/重算/并发单次消费；失败不进步；IPC 上限防溢出。
- 权限：可读父稿才可改；不可读/不存在统一 404；链查询按祖先可读性裁剪隐藏层；免费看
  是否改写/层数/可见主张；补丁查验按字素窗口/层、已购免费、重叠只计新字、长删除限窗口。
- 机器人：`ReaderView` 只由可见文本+公开主张构造；`truth_payload`/`risk_roll` 不进入上下文与 inbox；
  同源聚类不把十次转发当独立证人；同源相反主张计冲突。
- 证据：新测 **34 passed / 27.34s**（含旧路由端到端）；旧四文件 **23 passed / 27.72s**；
  机器人/情报旧回归 18 passed / 9.13s 与 45 passed / 30.07s；合并 **75 passed / 56.37s**。
- 残余：旧 `news_evidence` 仍按“卡主可读任意 variant”和旧 source_class 判定（改稿可能继承
  “正式公告”外观），建议后续证据 owner 对齐；旧 `/news/inbox` 响应模型暂未透出可选
  `is_rewritten/rewrite_layers/visible_claim`（服务层与 `/news/mutations/versions/{id}` 已有）；
  查验首轮只做可见字素窗口+层；默认费率为演示实验值，待产品定率；`spend_cash=0` 按预算 0 处理。

### 综合场景 E（鲨鱼咬断光缆）

- `test_shark_cable_acceptance.py` 在真实隔离房间内组合：世界事实（施工原因）→投递计划
  （维修工单优先→居民部分通知）→Alice 付费改写“鲨鱼咬断光缆”→定向转发给 Carol→
  独立巡检反证送给 Alice/Bob→公开公告只发原公开版本；证据包仅 Alice 可读；机器人只读可见信息；
  无市场反应/成交伪造。
- 结果：**1 passed / 4.33s**；断言包括世界事实与公司状态不变、原稿/改稿/反证/公开文本分离、
  未授权者不可读改稿/证据包、无订单/成交。
- 局限：未实现真实市场反应、交易结果、完整司法/证据裁判；反证为独立情报卡与证据包，不是正式
  合约裁决；改稿后的传播是定向直投（FORWARD），未实现自动扩散。

## 回归与测试

- 全量隔离套件（`pytest backend/tests -q -p no:cacheprovider --tb=short`）在本轮收尾时统一运行：
  **967 passed, 1 skipped, 3 xfailed, exit 0 / 924.03s**（墙钟 932.94s）；skip 为隔离探针父测试
  另行覆盖的子进程探针；3 xfail 为既有 G1/G2 DSL 缺口，未放宽。日志
  `pytest-tmp-check/design22-final-full.log`（忽略目录，保留本机证据）；真实库 before/after
  指纹一致（`ledger.db` 50,663,424 字节 / mtime 13:49:15 未变），无隔离失败标记。
- 关键定向复跑：
  - `test_news_market_quotes_purchase.py` + `test_news_market_delivery_semantics.py` +
    `test_intelligence_inventory_rights.py` + `test_news_market_legacy_adapter.py`：28 passed / 31.72s。
  - `test_news_idempotency.py` + `test_news_system.py` + `test_news_cash_costs.py` +
    `test_bot_e2e_regression.py`：23 passed / 27.72s（F 迁移后）；合并新 3 文件 75 passed / 56.37s。
  - `test_information_economy_performance.py`（完整 10 项）+ 认证/合约/新 P0.3：55 passed / 48.23s。
  - 模板/旧世界组合：28 passed / 42.07s；世界剧情/投递：19 passed / 25.49s；旧世界/公司/新闻 89 passed / 67.13s。
  - `test_account_reconciliation.py`：22 passed / 14.53s（排除认证世界 escrow/bond 表误判为玩家锁资）。
  - `test_shark_cable_acceptance.py`：1 passed / 4.33s。

## 文件规模与结构

- 新增/主要修改文件均控制 ≤1200 行：`world_template_room.py` 1128、`world_template_package.py` 965、
  `world_template.py` 864、`news_market.py` 1151、`news_inventory.py` 1142、`market_inventory_api.py` 921、
  `news_mutation.py` 791、`news_patch.py` 665、`news_delivery_runner.py` 1053、`news_tick.py` 1200、
  `attestation_service_schedule.py` 798（拆分后）、`attestation_reference.py` 696（拆分后）、
  `attestation_service_failures.py` 325、`attestation_reference_dependency.py` 468。
- 超过 1200 的旧文件：`services/contracts.py`（既有，1753；本轮再增 P0.3 逻辑但受 P7 结构测试
  对 `contract_rules.py` 范围约束）、`tests/test_news_idempotency.py`（旧文件原 1283，迁移后 1378）、
  `tests/test_fact_verification.py`（既有 1210，P7 结构测试显式豁免）。未为过测放宽这些豁免。

## P0.1 数据库保护与恢复可行性

- **事故**：本轮开始前，旧非隔离测试 `test_contracts.py` 等已清空默认
  `backend/data/ledger.db` 的部分表（accounts/orders/positions/ledger_entries=0；保留
  contracts=577、events=35464、news=1017、deliveries=29452 等）。本轮开始时只读确认。
- **二次改动**：隔离落地前，并行代理运行旧测试又使默认库 `accounts=14`、`positions=58`，
  根 `global_studio.db` 尺寸变化；发现后立即停止全部旧测试并补强制隔离。此后所有会话指纹
  校验通过，默认库未再变化。
- **备份**（只读 SQLite backup API，位于忽略目录 `pytest-tmp-check/backup/`）：
  `default-ledger-8223b6c.db`（13:38 复位后，accounts=0/positions=0）、
  `default-ledger-after-1349.db`（13:49 二次改动后，accounts=14/positions=58）、
  `backend/global_studio.db`、`root-global_studio-after-1349.db` 等。
- **恢复可行性**：现有备份无法恢复事故前的原始账户/持仓/订单；13:38 快照只含 contracts/events/news
  等且账户为空，13:49 快照含测试产物（14 账户/58 持仓、无账本分录），均不是完整历史状态。
  未在未经批准下覆盖/恢复真实默认库；未把损坏状态当作正常数据继续写入。
- **工程修复**：P0.1 conftest/audit/fingerprint 已阻止后续任何测试写真实库；旧危险测试已迁移。
  后续如需恢复开发默认库，应由产品/发起人确认使用哪份快照或重建全新演示库。

## 提交索引

`b74307c` 事务状态与隔离钩子 → `081ba93` P0.1 强制隔离 → `13dac1f` P0.3 认证失败暂缓 →
`9e21e1a`/`f87b387` P1.1 模板与快照 → `35974b4` P1.2/P1.3 剧情与投递边界 →
`4b4d8c8` 对账标记修复 → `b82b174` P2 改写/查验/真相隔离 → `686551e` P1.4/P1.5 黑市/库存/权利 →
`3bdf950` 旧商店测试迁移 → `4b40a1a` P0.3 性能/结构优化 → `60ad26d` 隔离证明测试 →
`3c7d550` 鲨鱼综合验收 → `d97f6b9` 旧新闻幂等/机器人测试迁移 → `59b5bfc` 事实核验泄漏断言稳健性。
本轮文档与验收记录随后单独提交。
