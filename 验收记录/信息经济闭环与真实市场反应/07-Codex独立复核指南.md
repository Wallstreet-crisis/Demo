# Codex 独立复核指南

> 本指南与 README、01 提交索引一起更新。复核时以实际提交与测试结果为准；不要把本文中“计划/待办”误读为已完成。

## 1. 本轮提交范围

截至本文编写时的提交（后续提交会追加到 01 和 README）：

- `62101cc` 版本级读取权与正式签发凭证（news_access / news_issuance / auth 保留身份初步修复 / evidence 版本规则）。
- `2da30c9` 旧 `/news` 路由权限旁路收紧与真实 token 回归；旧测试夹具迁移；保留 api.py 原有 AI 托管未提交 hunk。
- `8728de9` 玩家可见经济主张计价/展示与系统强度字段信任分离。
- `00ad40d` 世界大战/特殊情报牌的真实世界行动执行与原子回滚。
- `bed510a` 系统牌可信引导与机器人/做市商真实订单、成交和 trace。
- `1826874` 发送者读取兜底、保留身份扩展、trace 只读 schema 与 `/studio/market-reactions` 只读 API、AI 技能封装修正。
- `ce957a7` trace schema 下移 infra、证据 API 验证正式签发。
- `919869a` 正式世界行动只接受明确 executed 回执；trace API 测试。
- `6572605` 统一旧 `/news/propagate`、`/news/broadcast` 的投递回执、计费与一次反应。
- `39ac399` 鲨鱼光缆第二阶段 A–G 综合场景。
- `f05b323` 世界大战未成交委托综合场景（行数拆分见 `f6b0965`）。
- `f6b0965` 世界战争综合测试拆分；`a3ee40c` 旧改写/查验夹具 sender 修正（全量回归发现）。
- 收尾提交：验收目录、三份长期文档、升级记录与剩余清单；代码/测试 HEAD 为 `a3ee40c`，收尾文档提交为本文件所在 commit；以 `git log 26ca5dc..HEAD` 为准。

## 2. 优先查看的关键文件/函数

### 权限与签发

1. `backend/src/ifrontier/services/news_access.py`
   - `is_trusted_system_actor`（精确身份，不做别名扩张）
   - `_compute_basis` / `news_access_basis`（根版本所有权/出版者边界）
   - `can_read_variant`、`can_publicly_disclose_variant`
2. `backend/src/ifrontier/services/news_evidence_news.py`
   - `_issuance_view`、`_source_class`、`_news_access`、`_variant_relation`、`resolve_news_variant`、`_news_descendants`
3. `backend/src/ifrontier/services/news_evidence_trace.py`
   - `_held_variant_entries`（只枚举根版本的所有权；投递/作者另行加入）
4. `backend/src/ifrontier/infra/sqlite/news_issuance.py`
   - schema、`record_issuance`、`get_issuance`、`ensure_schema` 的事务/只读行为
5. `backend/src/ifrontier/services/news.py`
   - `emit_variant` 的签发分支和可信作者守卫
   - `deliver_variant`/`propagate_to_followers` 发送者可读性
   - `broadcast_variant_once` 公开披露权
   - `grant_ownership`（当前所有者/初始发布者、市场卡拒绝）
   - `list_inbox`/`get_variant_context` 的 `claim_panel`
6. `backend/src/ifrontier/infra/sqlite/schema.py` 新增表初始化顺序（`news_issuances`、`world_plot_instances`、`market_reaction_traces`）。
7. `backend/src/ifrontier/services/auth.py` 保留身份与 token 验证。

### 主张/机器人信号

8. `backend/src/ifrontier/services/news_mutation_claims.py`
   - `normalize_visible_claim`、`claim_panel_text`、`default_claim_text`、`claim_billing` 的方向豁免规则
9. `backend/src/ifrontier/services/news_mutation.py`
   - `_prepare_mutation`（总单位）、报价/提交的 claim 字段、版本 meta 的 claim diff
10. `backend/src/ifrontier/services/news_mutation_views.py`（隐藏祖先与 claim_change 裁剪）
11. `backend/src/ifrontier/services/news_intelligence.py`（`build_reader_signal` 不再信任主张的 strength/ttl/bias；`robot_news_text` 的固定面板）

### 世界行动与市场反应

12. `backend/src/ifrontier/services/world_intervention.py`
   - `validate_world_action_config`、`resolve_world_action`、`execute_world_action`、`build_world_hook`
   - 自动编号、`aftermath_of`、凭证 USED 校验、公开/候选/事实写入顺序
13. `backend/src/ifrontier/services/news_inventory.py::consume_intervention`（配置解析、凭证事务、失败回滚/模拟拒绝、回执）
14. `backend/src/ifrontier/app/room_engine.py` 的 hook 注入、服务构造与 schema 预建
15. `backend/src/ifrontier/services/system_guidance.py`
   - `parse_system_guidance`、`register_issued_guidance`、`delivery_observation`、`public_observation`、`consume_guidance`
16. `backend/src/ifrontier/services/commonbot_emergency.py`（`_resolve_bot_guidance`、`_execute_cohort_reaction`、持仓/现金截断、trace）
17. `backend/src/ifrontier/services/market_maker.py`（`_resolve_mm_guidance`、`tick_once` 的报价/引导边界与 trace）
18. `backend/src/ifrontier/services/market_reaction_trace.py` 与 `backend/src/ifrontier/app/market_reaction_api.py`（只读查询不建表、管理员范围）。

### 旧接口/认证

19. `backend/src/ifrontier/app/api.py` 的 `_authorize_public_broadcast`、`_authorize_propagate_sender`、`_authorize_legacy_grant`、`_require_news_operator`、`_propagate_core`、激活分支、bootstrap 保留身份。
20. `backend/src/ifrontier/app/authz.py` 的 `OPERATOR_PATHS` 逻辑。
21. `backend/src/ifrontier/services/user_capabilities.py` 的新闻封装。
22. `backend/src/ifrontier/services/news_delivery_legacy.py`（`paid_promote_variant`、`record_legacy_broadcast`、反应 marker/收敛）、`news_delivery_runner.py`（`deliver_targeted_recipient`、`react_once`、跳过 `legacy:` plan）。
23. 两个综合场景：`tests/test_shark_cable_market_stage2.py`、`tests/test_world_war_unfilled_order.py` + `world_war_unfilled_support.py`；旧 `test_shark_cable_acceptance.py` 不应被改写成“有交易”的假完成。

## 3. 最容易出严重问题的位置

1. **签发可信链**：`NewsService.emit_variant` 自动签发的条件（可信作者 + 根版本 + 正式来源卡）；显式 `issuance` 是否真的只能由代码/可信路径传入；API 请求模型不能携带 `issuance`；玩家能否通过新卡/父稿/标签取得 `FORMAL_ANNOUNCEMENT`。用证据快照的 `source_class`、`issuance.content_digest_matches` 与签发记录本身交叉验证。
2. **证据根版本边界**：`news_access_basis` 是否把 `OWNERSHIP`/`PUBLISHER` 错误应用到非根版本；`_held_variant_entries` 是否只枚举根；证据包/链/收件箱/库存之间是否有关联文本泄漏。
3. **claim 计费豁免**：只有 `news_mutation_claims.py` 规定的方向豁免条件；不要出现因自定义 `claim_text`、隐藏字段或仅改 JSON 键序而免费改变实质主张；同时检查“正文已经表达同一方向时”是否仍会重复收费。
4. **世界行动原子性/双重消费**：`consume_intervention` 在调用 hook 前后都检查凭证状态；hook 失败是否真回滚；两个实例是否自动编号且没有全局唯一锁；`WORLD_ACTION_*` 错误码是否可能留下半截事实/news。
5. **系统牌权限**：`register_issued_guidance` 是否只在冻结快照卡 + 运行时根版本时登记；是否有玩家伪造 `success_criteria`、`scenario_id`、卡类型或转发路径可以触发；TTL/轮次/同源重放是否只消费一次。
6. **机器人/做市商真实市场边界**：是否有任何测试或实现绕过了匹配直接改价格/账户；订单失败是否被吞掉而没有 trace；玩家可见主张 vs 隐藏 `truth_payload`/`robot` 未知字段；做市商风险/库存/现金/位置上限是否还在。
7. **旧路由绕过**：特别是 grant 给市场卡加共有人、私有派生/转发广播、propagate 无读者检查/先扣费、旧 activate 接受客户端文本、owner 之外的身份、管理员路由仅靠 player token。
8. **构建/事务**：新增 `market_reaction_trace.ensure_trace_schema` 在写路径是否可能在调用方事务内 DDL；`news_issuance.ensure_schema` 与 `schema.py` 初始化的顺序；读取路径不得建表。
9. **迁移/兼容**：旧房缺表、旧卡无签发、旧测试夹具“卡主可读所有派生”迁移是否正确而没有放宽安全断言。

## 4. 最小复现步骤（定向）

> 运行环境：`E:\CondaEnvs\ifrontier\python.exe`，在仓库根目录执行。本 DSH Windows 沙箱内由于临时目录/日志 ACL，可用本地 `pytest-tmp-check/run-pytest.cmd` 包装同一 pytest（只设置临时根/隔离根，不改 conftest 保护）；产品正常环境应直接使用 `python -m pytest`。不要在包装脚本里传末尾 `.`（会收集临时工作目录）。隔离由 `backend/tests/conftest.py` 强制。

### A. 版本权限与签发

```
pytest backend/tests/test_news_version_access_and_issuance.py -q -p no:cacheprovider --tb=short
pytest backend/tests/test_news_evidence.py backend/tests/test_robot_truth_boundary.py -q -p no:cacheprovider --tb=short
```

手工验证要点（测试已覆盖）：
- 系统 DISCLOSURE 卡 Root -> 证据 `source_class = FORMAL_ANNOUNCEMENT`，`issuance` 有值；同一卡 Bob 的秘密改稿对 Alice（卡主/出版者）解引用应 `UNAUTHORIZED`，不进 holdings/chain；Carol 的公开改稿是 `PUBLIC_REPORT`、`issuance=None`；可信系统更正为 `FORMAL_ANNOUNCEMENT` 且 `corrects_variant_id` 指向原 Root。
- 主卡所有权转移给 Dave 后，Dave 读 Root 可以，但读原持有人/他人私稿不行；Alice 仍保留她自己写的/收到的版本和她此前建的证据包；Alice 失去 Root 的 ownership 读取权。

### B. claim 计费/显示

```
pytest backend/tests/test_news_claim_billing.py backend/tests/test_news_mutation_billing.py backend/tests/test_news_patch_inspection.py -q -p no:cacheprovider --tb=short
```

复现 Codex 实验：父稿 “Weekly meeting.”、子稿 “Weekly meeting!”、claim_text 相同、两个标的 impact_map 对调方向，报价应为 3 单位而不是 1 单位（默认 1,2 费率下 7.00），且 `claim_panel`/`claim_text`/机器人的可见输入携带结构化方向；仅改标点但主张不变仍为 1 单位。只改主张而正文不变，在可见单位 >0 时允许；文本与主张都不变应 400 `NO_VISIBLE_CHANGE`。

### C. 旧路由

```
pytest backend/tests/test_news_legacy_permission_bypass.py -q -p no:cacheprovider --tb=short
```

该文件用真实 `IF_AUTH_REQUIRED=1` + `/auth/claim` token 运行。重点复跑：`gm` / `user:gm:audit` 不可取得可信系统权限；卡主不能广播私有派生；仅有收件关系的用户不能广播他人私稿；非所有者不可 grant；市场卡 grant 409 且库存 transfer 可正常移动；`/news/tick|chains/start|suppress` 玩家 token 403、admin token 200；`/players/bootstrap` 保留身份 403 且无账号。

### D. 世界行动

```
pytest backend/tests/test_world_war_intervention.py backend/tests/test_intelligence_inventory_rights.py -q -p no:cacheprovider --tb=short
```

- 配置两份独立 war 授权（或不固定键/实例），分别消费：应生成 `world-war#1`/`world-war#2`（或自动 seq）及各自事实/候选，第二份的 `aftermath_of` 指向前一份；重复消费 409。
- 删掉/破坏 `world_action` 后消费：409 `WORLD_ACTION_NOT_CONFIGURED` 或配置错误，凭证保持 ACTIVE，无世界事实/新闻。
- 让 hook 在写事实后抛错/候选前提不满足：事务回滚，凭证 ACTIVE，无半截事实。
- 直接服务调用 `allow_simulated=True` 仍可得到 SIMULATED 回执但不写世界；HTTP 无此字段。

### E. 系统牌/市场

```
pytest backend/tests/test_system_guidance_binding.py backend/tests/test_system_guidance_focus_chase.py backend/tests/test_system_guidance_market_reactions.py -q -p no:cacheprovider --tb=short
```

- 冻结快照场景卡发出运行时 variant 后：`system_guidance` 签发登记；目标 bot 实际收到该 variant 后触发且只触发一次；重复投递不叠加；玩家改写（depth>0）/复制新卡不继承，但其可见主张仍驱动普通 bot。
- 做市商：基线 spread 与引导后 spread/数量对比；真实卖单/买家跨过报价产生真实 `market_trades` 成交；轮次/TTL 用尽后恢复；资金不足、持仓上限、无库存等失败有 trace 原因；无任何 LLM 调用。
- 检查 `market_reaction_traces` 不含 `truth_payload`/`risk_roll`，包含收到的可见材料、判断、订单、真实成交和失败。

### F. 综合样局

- 见 [05-综合经济样局.md](05-综合经济样局.md) 的测试文件与命令。
- 复核重点：是否真的通过匹配成交、是否记录费用/持仓/P&L、是否没有脚本直接设置成交价/账户；A–G 对照是否从相同初始状态开始并解释“没有价格变化”的情况。

### G. 统一旧投递/反应

```
pytest backend/tests/test_news_delivery_unification.py backend/tests/test_news_idempotency.py backend/tests/test_news_legacy_permission_bypass.py -q -p no:cacheprovider --tb=short
```

- 复核重点：付费推广是否只对实际写入投递扣真实账本、partial 失败是否记 `PARTIAL`/只扣已写、同 key/同 correlation 是否不重复扣费/投递/反应、不同 exposure 是否只允许 attention/普通规则而一次性 guidance 不叠加、私有 receipt 是否仅本人 observer 可见且不泄露其他收件人/隐藏文本；`legacy:` plan 是否被 `advance_deliveries` 跳过。

## 5. 低成本定向回归命令汇总

```
# 权限/签发/证据
pytest backend/tests/test_news_version_access_and_issuance.py backend/tests/test_news_evidence.py backend/tests/test_news_evidence_integration.py backend/tests/test_robot_truth_boundary.py -q -p no:cacheprovider --tb=short
# claim/补丁
pytest backend/tests/test_news_claim_billing.py backend/tests/test_news_mutation_billing.py backend/tests/test_news_patch_inspection.py -q -p no:cacheprovider --tb=short
# 旧路由/认证
pytest backend/tests/test_news_legacy_permission_bypass.py backend/tests/test_auth_sessions.py backend/tests/test_permission_matrix.py backend/tests/test_information_api_security.py -q -p no:cacheprovider --tb=short
# 世界行动/库存
pytest backend/tests/test_world_war_intervention.py backend/tests/test_intelligence_inventory_rights.py backend/tests/test_news_market_quotes_purchase.py backend/tests/test_news_market_delivery_semantics.py -q -p no:cacheprovider --tb=short
# 系统牌/机器人/做市商
pytest backend/tests/test_system_guidance_binding.py backend/tests/test_system_guidance_focus_chase.py backend/tests/test_system_guidance_market_reactions.py backend/tests/test_bot_e2e_regression.py backend/tests/test_robot_truth_boundary.py -q -p no:cacheprovider --tb=short
# 统一旧投递/反应
pytest backend/tests/test_news_delivery_unification.py backend/tests/test_news_idempotency.py backend/tests/test_news_legacy_permission_bypass.py -q -p no:cacheprovider --tb=short
# 综合场景
pytest backend/tests/test_shark_cable_market_stage2.py backend/tests/test_shark_cable_acceptance.py backend/tests/test_world_war_unfilled_order.py -q -p no:cacheprovider --tb=short
```

完整回归必须在隔离环境下运行；大规模日志写入 `pytest-tmp-check/` 或验收记录指定位置，只把摘要写入本目录。不要把 `pytest-tmp-check/` 当成交付物。

## 6. 已发现风险/失败案例（复核时已知）

- `gm` 别名曾可被玩家领取并令 `is_trusted_system_actor` 为真，已由 `auth.py`/`news_access.py` 修复并加入回归 `test_news_legacy_permission_bypass.py::test_player_named_gm...`。
- 旧测试夹具 `test_news_evidence.py::_deliver` 曾用非作者的 informant 发送 reporter 的版本；服务层发送者校验后改为系统发送者。`test_permission_matrix.py` 旧 relay 夹具同理。
- 旧 `news_inventory.consume_intervention` 在无 hook 时返回 `EXECUTED/simulated:true`，已由 `00ad40d` 改为正式路径拒绝，旧库存测试已迁移。
- 系统牌引导若注册不在场景发版事务内，崩溃会留下“有稿无指引”或“有指引无稿”；`news_tick._emit_scenario_variant` 已合到同一事务，但仍应检查失败释放 card 的测试。
- 旧 `/news/propagate` 曾在发送者无权限时先扣费、返回 delivered=0；现在先校验并能按实际成功投递计费（详见 04/01 中统一投递提交）。
- 世界行动发布未接 reactor/引导的做市商自动反应：见 06。
- 首次全量回归（`pytest backend/tests`）发现 2 个旧改写/查验夹具以 Alice 身份发送 Bob 的私有版本，被本轮发送者读取校验正确拒绝：`test_news_mutation_billing.py::test_three_people_relay_bills_per_player_and_keeps_every_layer` 与 `test_news_patch_inspection.py::test_revert_chain_reveals_each_layer_only_at_its_own_price`。已在 `a3ee40c` 改为由实际作者 Bob 转发；未放宽校验。第二次全量回归结果见 04。

## 7. 实际账本、世界事实与测试产物位置

- 测试内房间数据库在 `pytest` 的 `tmp_path` / 隔离会话根下；被忽略目录 `pytest-tmp-check/` 下保存日志、备份、临时隔离根（非产品交付）。真实默认库 `backend/data/ledger.db` 与 `backend/global_studio.db` 不应被测试修改；本目录 04 记录最终隔离指纹/测试摘要。
- 具体测试用例如需查看中间数据：根据测试名在对应 `tmp_path` 下查找；`test_shark_cable...`、`test_world_war...`、`test_system_guidance...` 都使用真实 SQLite（订单/成交/库存/事实/事件表）而非模拟账本。世界事实表 `world_fact_records`/`world_fact_publications`、剧情 `world_plot_instances`、库存 `news_inventory_instances`/`news_inventory_events`/`news_market_receipts`、新闻 `news`/`news_deliveries`、订单/成交 `orders`/`market_trades`、trace 表 `market_reaction_traces`。
- 默认库事故的只读备份与指纹记录在 `pytest-tmp-check/backup/` 与升级记录，不得拿它们当正常数据。

## 8. 不应被误认为已实现的能力

- 真实在线大模型/秘书生成式叙事、前端页面、完整战争/企业经营模拟、完整人口城市模拟。
- 通过新闻/系统牌单方面指定成交价、保证成交、强制机器人交易、任意脚本执行。
- 新闻/合同/认证所有旧接口都已统一为 delivery_plan；以 01 报告的最终未迁移列表为准。
- 所有正式公告的旧数据都已迁移；本轮没有自动回填。
- 市场支持任意做空、杠杆、强制清算或完整证券借贷；综合场景在现有持仓/限价单/回购能力内验证。
- 世界事实的自动经济连锁影响（战争改变宏观条件、企业融资/经营自动调整）尚未实现；只实现了受控世界行动/事实/剧情候选/新闻/参与者反应。
- 所有玩家/秘书/前端都可用的 trace 查询；目前 `/studio/market-reactions` 是管理员只读入口，服务层查询给测试/后续前端使用。
- 所有规则都可零成本造谣或保证盈利；价格仍由真实订单簿与资金/库存约束决定，场景中有未成交的正常结果。
