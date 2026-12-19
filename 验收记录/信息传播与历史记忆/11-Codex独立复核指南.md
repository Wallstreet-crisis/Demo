# 11 Codex 独立复核指南

> 目的：让独立复核者在最短时间内核对“本轮确实交付、证据不是假绿、没有越过红线、残余如实记录”。  
> 基线/分支：`feature/presence-pause`；设计 25/26 文档基线 `d01ab2c`；本轮提交：
> `33eba49` M1 时间队列/延迟反应与反证、`ca6027a` M2-A 病毒传播与版本竞争、`dbba8af` M2-B 生命周期/观察者历史/AI 有界记忆、`4da1fd6` M3 现金推广/压制/托管、`2964171` E（审计、正式 A–F 实验、文档、最终测试、`claim_task` 并发修复、M3 cold-room bootstrap、`news_lifecycle_tasks`/reader context 拆分补齐、`list_inbox` 同刻 tie-break）；最终全量 1275 passed/1 skipped/3 xfailed/1102.24s。

## 1. 先看什么（10 分钟）

1. `git log --oneline -6`、`git show --stat` 四个里程碑提交；确认 `git status` 仅剩用户 WIP（`app/api.py` 69 行 AI 托管/引导 hunk、`infra/llm/client.py`、`services/user_hosting_agent.py`、`设计/07`、`设计/18`、未跟踪设计文档）与本轮未提交文档/实验目录；**真实默认库未被写入**（见 §4）。
2. 本目录 `README.md` 阅读顺序、`00` 范围/基线/WIP、`01` 开工调用链；然后按 02→03→04→05→06→07→08→09→10。
3. `git diff bacb0de..HEAD --stat`（或 `git diff d01ab2c..HEAD --stat`）看代码/测试范围；确认四个里程碑提交按功能拆分，旧测试 pin 未改断言/未删/未放宽（08 §2、09）。
4. 关键红线核对：无假成交/直接改账户/直接调用机器人反应函数来证明生产路径；新验收走真实 HTTP/房间/生产队列/撮合/账本；在线 LLM 被拦截；真实默认库指纹不变。

## 2. 最短复现命令（隔离临时房；日志落 `pytest-tmp-check/`）

```powershell
$py = 'E:\GitClone\Demo\pytest-tmp-check\run-pytest.cmd'

# M1：Lead 真人窗口 + 定时套件（真实 HTTP/队列/撮合/账本；约 4 分钟）
& $py backend/tests/test_news_time_lead_acceptance.py backend/tests/test_news_time_queue.py backend/tests/test_news_time_m1.py backend/tests/test_news_time_counterevidence.py backend/tests/test_news_bot_timing.py backend/tests/test_news_bot_guidance.py -q -p no:cacheprovider --tb=short

# M2-A：传播/窗口/私密/去重/真 cohort reaction（约 45 秒）
& $py backend/tests/test_news_propagation_forward.py backend/tests/test_news_propagation_natural.py backend/tests/test_news_propagation_views.py backend/tests/test_news_propagation_rooms.py -q -p no:cacheprovider --tb=short

# M2-B：生命周期/历史/HTTP/100-vs-10000（约 80 秒；性能打印用 -s）
& $py backend/tests/test_news_history_lifecycle.py backend/tests/test_news_history_service.py backend/tests/test_news_history_api.py backend/tests/test_news_history_performance.py -q -p no:cacheprovider --tb=short

# M3：推广/压制/预算/HTTP/timed（约 80 秒）
& $py backend/tests/test_news_economy_promotion.py backend/tests/test_news_economy_suppression.py backend/tests/test_news_economy_budget_audit.py backend/tests/test_news_economy_http_permissions.py backend/tests/test_news_economy_timed.py -q -p no:cacheprovider --tb=short

# 独立权限/泄露/伪造任务/经济并发审计（约 60 秒）
& $py backend/tests/test_news_flow_permissions.py backend/tests/test_news_time_audit_leaks.py backend/tests/test_news_time_audit_economy.py -q -p no:cacheprovider --tb=short
```

最终全量：见 09（`backend/tests -q -p no:cacheprovider --tb=short --junitxml=pytest-tmp-check/junit-final.xml`，日志 `pytest-tmp-check/full-final.log`）；不要用旧轮 1110 数字，也不要只用 owner 的局部复跑代替最终全量。

## 3. 重点核对点（不做“看起来已实现”的接受）

| 声明 | 最小核对 | 期望/陷阱 |
|---|---|---|
| M1 真人窗口 | `test_news_time_lead_acceptance.py`（`-s` 看 `M1-LEAD`） | 真人订单 `created_at=T0`；13 bot 送达 T0；6 bot 订单 `T0+12s`；任务 DUE/DONE 各一次。不是暂停/假成交，也不直接调用 `maybe_react`。 |
| 反证四时序 | `test_news_time_counterevidence.py`（`-s`） | 决定前/同刻→HOLD 或合并一次判断；挂单后→真实 `cancel_order` 不新开反向；成交后→trades/现金/订单 FILLED 不回滚。 |
| 暂停/恢复/重启/积压 | `test_news_time_m1.py` | 暂停 tick `claimed=0/attempts=0`、PENDING 保留；恢复一次；重启后每账户 ≤1 单；假日 18 任务跨 >86400s DEFER 后开市全 DONE/3 symbol 真实单；空房 due-only 不随机 spawn。 |
| 旧测试兼容 | `test_commonbot_emergency_trigger.py` 等 11 个模块 + `news_time_legacy.py` | 只 pin legacy，未改旧断言/未删；legacy 下旧即时路径仍工作；新 timed 显式断言。`test_news_idempotency` 等旧数见 08 §2.3。 |
| M2-A 传播 | `test_news_propagation_*` | 两跳由真实收件驱动；窗口绑根 180s 不续期；多路重复只 1 条 receipt/1 次首收反应；私有不自动扩散、手动保持 PRIVATE；未收 root 不泄露 id/时点；真实 M3 suppression 在 send 前拦。 |
| M2-A 首收→反应 | `test_news_propagation_natural.py::test_first_receipt_enqueues_real_cohort_reaction_task_once` | 2 首收→2 真实任务、delay 12–24s、执行 HOLD；重复提及不增任务。注意“中性文本 HOLD、0 订单”是策略结果，不是没调度。 |
| M2-B 观察者历史 | `test_news_history_*` + 独立 HTTP 审计 | `/history/*` 必须真 token；observer/player_id 等覆写 400/403；未收 root/隐藏真相/他人收件/私聊/未来事实不泄露；`as_of` 不回填后来获知；两房两观察者不串读。 |
| M2-B 有界记忆 | `test_news_history_performance.py -s` | 100 vs 10k：reader 372 token/2 组/4 材料且选择上下文逐字节相同；items 20/页、chronicle ≤20、current ≤3；DB 1.5MB→7.25MB；查询计划走索引；无全历史返回。 |
| M3 资金 | `test_news_economy_*` + `test_news_time_audit_economy.py` | 预留=spent+channel_fee+refunded+released；压制 remaining=reserved-spent-refunded；25%/100% 渠道费；失败全退；已送达/成交不回滚；并发同 key 只扣一次；重启/暂停；真实 timed 送达→反应任务→真实 bot 订单；被压制 0 送达/0 任务/0 订单。 |
| 权限/运维边界 | `test_news_flow_permissions.py`（12 tests） | 新经济/forward/flow/history 匿名/伪造/跨房/admin 不得越权；owner-only 404 与不存在一致；旧 `/news/suppress` 玩家 403、无 admin 401、admin 非法链进入业务 400；`api.py` 不接受玩家新经济权限。 |
| 不是“假绿” | 检索 `xfail`/`skip`/`monkeypatch` 直接写账户 | 本轮未用 xfail 隐藏失败；生产路径测试没有直接改账户/伪造成交；少数 `pytest.skip` 仅旧 legacy propagate 路由不支持时（应实际不 skip；检查输出）。 |

## 4. 红线与真实库指纹

- 用户 WIP 必须保持未提交/未覆盖：`app/api.py` 仅 AI 托管/引导/bootstrap 新闻 hunk（`git diff --stat -- app/api.py` 应约 69 行）、`infra/llm/client.py`、`services/user_hosting_agent.py`、`设计/07`、`设计/18`、根/设计未跟踪文档。
- 真实默认库（开工/收尾应一致）：`backend/data/ledger.db` 50,663,424 bytes / 2026-12-18 13:49:15 / SHA256 `8FF0A01FD1C1107A49F037388679DDEE0522272B88A8959644ED8AB9A04A3DE0`；根 `global_studio.db` 73,728 / 13:49:15 / `89762187BD7E05C36CBD694564F119C24E41A1272465B08FDCFD76E280E65192`；`backend/global_studio.db` 98,304 / 2026-12-17 16:19:27 / `00474039FE2FDB4B3D01A02ABABBD508DE52973FF725791B889EB668A6DE59DF`。测试只写 `pytest-tmp-check/`/临时房。收尾复测见 09。
- 旧 `/news/propagate` 500/1.0（旧基线）与旧 `/news/suppress`（仅运维）保留；新推广 flat 2/5/10、新压制/预算/托管只走新路由/服务；自然传播无渠道费。不要用旧路由/旧即时测试结果证明 M1/M2/M3 新行为。
- 旧场景 timed 覆盖缺口：世界战正式房/未成交、shark stage2/pricing/counterfactuals、十三人、intelligence balance、部分旧正式房目前靠 legacy pin 保旧基线；不能把它们说成 timed 证据（08 R-05/10）。

## 5. 已知未验证/残余（复核者应主动检查是否被夸大）

- **最终全量**：首轮（12:02，冻结树）为 **1274 passed / 1 failed / 1 skipped / 3 xfailed**；唯一失败是 `test_intelligence_inventory_rights.py` 的 inbox 50 条窗口：M1 把 `news_deliveries.delivered_at` 统一为房间/经济时钟后，旧夹具多次投递同刻，`list_inbox` 仅按 `delivered_at DESC` 导致同刻顺序不稳定。已改为 `delivered_at DESC, rowid DESC`，失败用例单跑通过；**修复后全量重跑：1275 passed / 1 skipped / 3 xfailed in 1102.24s，exit 0**（`09` §1）。复核时仍可检查首轮 1274/1 的记录，确认不是隐藏失败。
- 极端进程崩溃（订单/state 写入后）故障注入未覆盖；当前为 handler 抛错 + 重试/重启/重放。
- 多进程同时写同一 SQLite、`pre_send_check` 同 opportunity 不同 dedupe_key 的 DB 级唯一约束未加；只有进程内线程并发 + `BEGIN IMMEDIATE` + 真实 server restart。
- 自然传播默认概率 0.6/目标 1–3/fallback 开启未大样本调参；手动转发不同 key 可绕 `MAX_EDGES_PER_VARIANT`（极端刷手动）；`_excluded_targets` 读该 variant 全量 deliveries/edges。
- AI 记忆 400 token 为确定性裁剪，不承诺覆盖全部历史细节；旧存档不迁移/不回填；百万级/跨多月历史、多房间并发压测未做。
- 旧 operator 路由 `_news_tick_engine`/`_commonbot_emergency_runner` 仍 module-global（跨房共享配置/调度状态；严格鉴权下 admin-only）；admin-only trace 原始 materials 可能含未收祖先 id；`IF_AUTH_REQUIRED=0` dev 旁路；`Idempotency-Replayed` 响应体 `idempotent:false`（header true）。
- 正式 A–F timed 实验覆盖/成本/结论以 06 与 `experiments/` 为准；探索性 legacy 行明确 `formal=False`，不得混作正式结果。

## 6. 文档/数据索引

- 验收总览与分篇：本目录 `README.md`、`00`–`11`。
- 实验：`experiments/费率与预算表.md`（公式/预算）、`experiments/exploratory/REPORT.md`（探索性 legacy，`formal=False`）、`experiments/formal_timed/`（正式 timed，以 06 为准）；`backend/tools/news_time_experiments.py` CLI + `backend/tests/test_news_time_scenarios.py`。
- 根文档：`项目当前状态.md`、`后端架构与模块索引.md`、`后端剩余工作清单.md`、`后端升级记录.md`（由 docs-steward 更新到本轮最终状态）。
