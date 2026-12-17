# 设计 23 正式房间与信息经济验收记录

本目录保存正式房间验收的可读记录（Markdown）；原始 JSON 与测试日志位于被忽略的
`pytest-tmp-check/room-records/`、`pytest-tmp-check/perf-design23*/` 与
`pytest-tmp-check/room-acceptance-final.log`。所有记录均由隔离临时房间生成，
未使用真实在线模型或正式存档。

## 场景记录

| 记录 | 覆盖 | 结果 |
|---|---|---|
| `room-late-report-terminal-refusal.md` | 《迟到的举报》终局后再挑战：普通挑战期已过且未 opt-in `late_evidence` → `LATE`，无押金、无复核、无 adapter、保证金未消耗；D211 关案释放 | PASS |
| `room-late-report-pursuit.md` | 《迟到的举报》允许迟到追索：唯一证据在 D200 受理后立即停房重启，生产调度自动复核 `CORRECTION v2/FOUND`，原报告保留/`SUPERSEDED`，固定版不付、跟随版与奖励约各付一次；D201 重复投递/新挑战、再次重启、D361 关案 | PASS |
| `room-seventh-guarantee.md` | 《第七份担保》：玩家机构注册与真实合约注资 15,000；6 笔前序担保（含 B4 EXCEPTION、B5/B6 同刻并发挑战）；B7 5,000 超限拒单→`allow_degrade_guarantee` 降 2,500；共享保证金预留/消耗/释放；B7 复核支付；`begin-exit`/`complete-exit` 离场与重启；本人/授权客户/普通旁观者披露与 unknown 敞口 | PASS |
| `room-lifecycle-open.md` | 真实开房：默认认证世界显式初始化（2 机构/4 零余额账户/2 事件，零资金）、重复开房/重启幂等、零 bond 时真实拒单、生产调度启动 | PASS |
| `room-lifecycle-clock.md` | 暂停、恢复、4x 加速、暂停中重启锚点持久、恢复不补算、切回 1x | PASS |
| `room-lifecycle-isolation.md` | 两房同玩家号/同业务键/不同时钟完全隔离；跨房 token 401；仅 A 推进时 B 现金/案件/事件不变 | PASS |
| `room-lifecycle-stop-sentinel.md` | 停房后无后台回调（静默期账本/事件/合约不变）；重开后到期只付一次 | PASS |
| `room-lifecycle-attestation-tick.md` | 默认机构 HTTP 委托 `NO_OBJECTION`；到期后生产调度自动签发 `DEFAULT_PASS v1`（0 adapter 调用）；重复周期幂等；旁观者 generic 404 | PASS |

场景步骤均由真实 HTTP 应用入口与生产 `RoomManager` 启停/生产调度器驱动；
不直接调用认证 `tick`/复核、不手填声明、不直接改账本/账户/合约状态。
私人新闻/情报作为**输入种子**由房间真实 `NewsService` 投递（无生产 HTTP 路由），
私信、声明、证据包、材料、挑战、信用/担保与退出均走 HTTP；记录中已注明。

## 性能与结构记录

| 记录 | 内容 |
|---|---|
| `perf-service-attestation.md` | `tools/bench_information_economy.py --only attestation,structure --scales 500,1000 --repeats 1`（HEAD `d790fdc`）：500 案 idle 175.8ms / due_pass 2.17s / periodic 4.73s；1000 案 idle 317.9ms / due_pass 4.20s / periodic 8.88s；全部 checks PASS；P7 固定扫描清单内源码 54 文件 27,586 行、测试/夹具 20 文件 13,485 行，>1200 行仅既有 `services/contracts.py` 1595 与 `test_fact_verification.py` 1210；无 services 直接双向 import；本轮新增/拆分文件另审全部 ≤1200。 |
| `perf-room-scheduler.md` | `tools/bench_room_information.py`：真实 `ContractRuleScheduler(attestation_service=...)` 单房/两房。1000 案 idle 周期约 0.18s；1000 案到期 NO_OBJECTION 约 3.2s；1000 案到期 PERIODIC 约 7.8s；繁忙房 1000 案 tick（7.67s）进行中，另一房（1 案）首个 tick 约 38.5ms 完成并继续推进 139 个后续周期，无错误。 |

## 测试与提交索引

- 房间验收（3 文件 / 8 项）：`test_room_information_lifecycle.py`（5）、`test_room_late_report.py`（2）、`test_room_seventh_guarantee.py`（1）；`write_retries == []`，无锁重试。
- 最终合并隔离回归（35 文件）：**239 passed，200.12s，exit 0**（含设计 23 指定 17 文件 + 房间/空间/并发/schema/信息 API/时间线/隔离兼容/合约原子；排除非隔离 `test_contracts.py`、`test_room_isolation.py`）。
- 并发修复回归：`test_room_write_concurrency.py`（`BEGIN IMMEDIATE` 红→绿）。
- 信息 API：`test_information_api_flow/security/idempotency/materials/service_exit.py`（15 项）。
- 世界/只读/事务：`test_attestation_world_initialization.py`、`test_readonly_world_boundaries.py`、`test_room_schema_transactions.py`。
- 提交：`a1e77df` 调度顺序、`0fd09bc` 事务建表/连接登记、`6b573d7` 表达式索引 json_valid、`b49e653` 显式世界/只读边界、`6f9a0b7` 信息 API、`c3e12ca` 材料与退出、`d790fdc` BEGIN IMMEDIATE、`e6162e3` 房间基准、`d5493d1` 房间接入与验收测试；文档/记录提交见 `git log` 最新。
