# 设计 23 房间级调度基准

- 生成时间：2026-12-17T13:29:15.964111+00:00
- Python 3.11.15；隔离 SQLite 房间（输出目录），确定性离线 adapter；无网络/模型/正式库。
- 驱动：真实 `ContractRuleScheduler(attestation_service=...)` + 生产 `AttestationService.tick(now=None)`；每房独立任务/连接上下文。

## 1. 单房生产调度周期

| 负载 | 案件数 | 构建 s | 周期 s | 认证 tick s | 声明 | adapter | 错误 |
|---|---:|---:|---:|---:|---:|---:|---|
| idle 1,000 open cases (one scheduler cycle) | 1000 | 9.954 | 0.1818 | 0.188 | 0 | 0 | 0 |
| 1,000 due no-objection cases (DEFAULT_PASS) | 1000 | 5.877 | 3.2237 | 3.219 | 1000 | 0 | 0 |
| 1,000 due periodic cases (offline adapter reports) | 1000 | 13.542 | 7.7864 | 7.797 | 1000 | 1000 | 0 |

## 2. 一房繁忙时另一房推进

- 繁忙房：1000 个到期 PERIODIC 案件，首个 tick 7.672s，声明 1000，adapter 1000。
- 空闲房：1 个到期 PERIODIC 案件；在繁忙房首个 tick 尚未结束时，空闲房首个 tick 用时 38.49ms 完成、当时声明 1、adapter 1；
  从空闲房首个 tick 完成到繁忙房 tick 结束前（约 0.35s 观察窗），空闲房再完成 4 个周期；繁忙房整个 tick 期间空闲房共完成 139 个后续周期，无错误。
- 繁忙房首个 tick 耗时 7672.0ms；两房总墙钟 7.747s。
- Checks：{"free_advanced_while_busy": true, "free_claims": true, "busy_claims": true, "busy_adapter_calls": true, "free_adapter_calls": true, "no_errors": true}

结论：重认证 tick 在 worker 线程执行，同一事件循环内另一房间的调度和 HTTP 写路径不被长 tick 阻塞；每个房间只有一个认证 tick 入口，且 `BEGIN IMMEDIATE` 使 HTTP 写与调度写串行化而不再出现 deferred upgrade 的 `database is locked`。
