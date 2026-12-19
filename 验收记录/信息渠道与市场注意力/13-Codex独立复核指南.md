# 13 Codex 独立复核指南（round 26）

> 本文件给独立审计者/下一轮 Codex 使用；发现的问题请按最小复现提交，不要直接改产品。  
> 工作区：`E:\GitClone\Demo`；环境：`E:\CondaEnvs\ifrontier\python.exe`；当前提交见 `git log --oneline -6`。

## 1. 快速复核命令

```powershell
# 定向新验收（约 2–3 分钟）
& E:\GitClone\Demo\pytest-tmp-check\run-pytest.cmd `
  backend/tests/test_news_channel_policy.py `
  backend/tests/test_news_attention_channels.py `
  backend/tests/test_news_inspection_timed.py `
  backend/tests/test_news_stability_round26.py `
  backend/tests/test_world_war_timed_chain.py `
  backend/tests/test_news_channel_convergence.py `
  backend/tests/test_news_independent_audit_round26.py `
  backend/tests/test_thirteen_lies_full.py `
  backend/tests/test_thirteen_lies_min.py -q -p no:cacheprovider --tb=short

# 旧基线迁移/权限（约 1 分钟）
& E:\GitClone\Demo\pytest-tmp-check\run-pytest.cmd `
  backend/tests/test_news_public_listing.py `
  backend/tests/test_news_patch_inspection.py `
  backend/tests/test_news_claim_billing.py `
  backend/tests/test_news_propagation_forward.py `
  backend/tests/test_news_propagation_natural.py `
  backend/tests/test_news_propagation_views.py `
  backend/tests/test_news_propagation_rooms.py -q -p no:cacheprovider --tb=short

# 实验重跑（约 1 分钟；输出 CSV/JSON）
& E:\CondaEnvs\ifrontier\python.exe backend\tools\news_channel_experiments.py `
  --out 验收记录\信息渠道与市场注意力\experiments
```

完整全量结果与真实库指纹见 11；每个测试用隔离临时房，不触碰 `backend/data/ledger.db`。

## 2. 已确认修复（不得回退）

1. `3ad9da1`：普通玩家公开只写 `news.listed`；运营/系统才广播；普通/运营幂等范围分离。
2. 陌生 `/news/forward` 不再直接排紧急反应；进入 10–30s 阅读周期、每周期 1–3 组、重复/不同 key 不增抽签。
3. 付费曝光不被未读私人收件吞；已判同版本再推广不重复紧急判断；私人渠道不可被压制。
4. 关注/合约私聊仍 ACTIVE；系统/剧情/业务保留授权；自然起点需有效曝光或阅读。
5. 查验 HTTP 接受后 6–12s 才完成，结果查询完成前 202 无内容；暂停/重启/幂等；四条真实时间线。
6. `thirteen_lies` 迁移到运营强制广播 + 房间 runner；未回退 `3ad9da1`。
7. timed 世界大战从真实黑市/库存/销毁/消耗到事实/剧情/投递/延迟判断/订单。

## 3. 仍需独立审计的高风险点

| 风险 | 现状 | 最小复现建议 |
| --- | --- | --- |
| 免费陌生转发仍可让 6 个 bot 在 10–34s 后交易 | 注意力机制使然；每 bot 只有一个候选时仍会读 | 给 bot 同时发 5+ 不同源来稿，检查只读 2 组/周期与剩余顺延；不能仅凭“最终有交易”判缺陷 |
| 非默认 cohort 策略/默认全 HOLD | 默认 6 cohort 仍 `conflict_hold`；first/latest 仅测试自定义 cohort | 审计是否要求默认生产 cohort 直接分配不同策略；当前未做 |
| 查验失败关闭无自动退款、覆盖更新失败仅日志 | 05/12 已记录 | 接受后撤读取权/改链，到期查询应 409 且钱未退；评估是否需退款任务 |
| 旧 legacy 即时路径/直接 service 查验同步 | 兼容旧测试/脚本 | 用 timed HTTP 验证延迟；确认没有生产路由走 legacy 免费全服 |
| 手工转发不同 key 绕 200 边上限 | **已修**：`forward_manual` 检查 `当前变体总边数 + 本次目标数 > 200` → 409 `EDGE_LIMIT`；幂等重放不计；测试见 `test_news_stability_round26.py` | 复核：cap=4 下 4 条后第 5 新 key 应 409；旧 key 重放 200 且边数不变；并发同/不同 key 仍需审计 |
| `_excluded_targets`/历史扫描/大表性能 | 上轮残余；本轮新增候选/收件索引与上限 | 构造 10k+ 收件/历史，测候选查询/自然目标查询耗时与扫描行数 |
| 多进程 SQLite/kill -9/半提交 | 未实测；仅暂停/重启/幂等 | 隔离进程强杀后重启，检查重复订单/重复收费/覆盖 |
| 旧 operator/模块级全局多房状态 | timed 已测隔离；legacy 未全清 | 两房并发走 legacy `/news/propagate`/broadcast，核对 runner/任务/收件归属 |
| 联盟/阶级完整实跑 | 预算公式行 + 单样本；未穷举 50k/200k/1M × 5 档 × 13 人 | 用实验脚本扩展到多身份/多轮；核对 65 预算只拦 13 条（16.7%）是否仍成立 |
| 世界战未逐条 timed 映射 | timed 已覆盖核心链、假新闻/旧闻再推/销毁 409、开战前高价 SELL 未成交、假新闻仅市场误反应；失效引导由 M1 `test_news_bot_guidance` 覆盖（legacy 引导路径）；延迟到达/后续条件/旧闻后引导仍待迁入 | 继续映射剩余分支；不要把 legacy 引导结论当作 timed 世界大战全覆盖 |
| Hosted Agent prompt 无 token/字符预算 | 实测 10 公开+10 私人+5 新闻（600 字）≈26,606 字符/6,677 tokens；无未收到内容泄露；`user_hosting_agent.py` 是用户 WIP，未改 | 见 14；评估在 prompt 前加预算/正文截断；不要在未确认时覆盖 WIP |
| 10k 收件规模性能 | 候选查询加索引后 p50 49.6ms（原 123.4ms），无 TEMP B-TREE；reader context 402ms；tick 40 个到期任务 p50 2.6s；DB 10k 行约 10.98MB；见 08 §2.1/`experiments/stability_bench.json` | 复核 `EXPLAIN QUERY PLAN` 与 `test_news_scale_round26.py`；继续压 100k/长时间/多进程 |
| 100k 收件规模性能 | 候选查询 p50 45.6ms（与 10k 基本持平）；DB 99.0MB；reader context **2,046.8ms**（100k 历史下逐来源查询/方向计算）；tick 40 任务 3.1s；见 08/`stability_bench_100k.json` | 复核候选有界性；评估 reader context/历史扫描缓存/索引；仍缺小时级/多进程/kill -9 |
| reader context 热点 | 20k profile：807ms 中 `build_change_groups` 793ms；257 sqlite execute、120 次逐来源 `_direction_for`/`build_reader_signal`、`observer_card_known_variants` 383ms；见 `stability_bench_profile.json` | 优化候选：缩小 known snapshot、批量查询、缓存方向/元数据、无新收件复用；勿破坏 400 token/2 组/冲突语义 |
| 慢机构延迟与 tick horizon | 13 源联盟中慢机构反应可到 52.3s（due ~58.3s）；只 tick 到 70s 会看到 1 个 CLAIMED（下一 tick/租约续跑）；tick 到 130s 后 65/65 DONE、65 首判、无 CLAIMED | 复核 tick 截断后续跑/租约；勿把 70s 快照当最终结果；检查 `news_time_tasks.status='CLAIMED'` 是否会在下一 tick 完成 |
| `news_time_scenario_support` 2800 行拆分 | 未做 | 按模型/驱动/报告拆模块，保留入口兼容 |
| `commonbot_materials` 1234 行、`commonbot_emergency` 1205 行 | 略超 1200 行建议线（本轮新增策略/标记） | 评估把 `attention_style` 选择/判断标记抽到小模块；不新增第二套引擎 |
| 长期运行 p50/p95/max、内存、DB 体积 | 未测；仅稳定性测试 | 独立压测工具跑小时级/万级历史，输出曲线 |

## 4. 审计产出要求

- 新测试只放 `backend/tests/test_news_independent_audit*.py`；隔离房/只读优先；发现问题给 Lead/owner 最小复现、期望/实际、最近提交。
- 不修改产品代码、不提交真实库/用户 WIP；不删除/放宽旧断言；迁移必须说明原因并保留安全断言。
- 审计结论请追加到本文件 §3 或新 `验收记录/信息渠道与市场注意力/13-审计发现-*.md`。

## 5. 本轮 Lead 对抗性审计（非独立）

独立审计子代理自 round 1 起多次尝试（`history-memory` 5 次、`legacy-guard` 1 次）均因 provider **QUOTA 429** 无法启动（累计 6 次，跨 6 个 goal rounds）；Lead 补写 `backend/tests/test_news_independent_audit_round26.py`（**4 passed / 19.24s**）：免费公开重复 key 永不再产生收件/周期/订单；10 个不同陌生来源共享 1 个周期且每周期最多读 3 组；私人手动转发不受压制、同源付费推广被拦且攻击者仍付 25% 被拦费；旧 `/news/propagate` 免费路径只到 followers（无 follower 0 收件，1 follower 只 1 收件），不是免费全服。该文件**不能替代**外部独立审计，请按 §3 继续审计。

**阻塞状态（round 6）**：上述 QUOTA 429 条件在连续多轮保持不变，外部独立反向审计无法在本会话启动；因此该目标项标记为外部阻塞，需恢复子代理配额或由外部审计者按 §3 执行。其余产品/测试/验收/根文档交付已完成，最终全量 `3d156ac` 1307 passed / 0 failed。
