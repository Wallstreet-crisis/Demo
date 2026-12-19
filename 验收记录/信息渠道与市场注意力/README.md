# 信息渠道与市场注意力（round 26）

任务书：[设计/28-信息经济收敛、机器人注意力与长期运行任务书.md](../../设计/28-信息经济收敛、机器人注意力与长期运行任务书.md)

## 交付索引

- 00 任务范围与基线（含 `3ad9da1` 基线 1274/6 失败归因与 thirteen-lies 迁移）
- 01 渠道矩阵；02 私人分享与接收权限；03 注意力/阅读周期；04 冲突行为；05 查验延迟与四条时间线；06 渠道/预算/冲突实验；07 timed 世界大战；08 长期运行；09 恢复/多房；10 权限/证据；11 全量与指纹；12 隐私/证据边界；13 Codex 复核指南。
- 14 Hosted Agent 公开/私人上下文成本审计（只读；实测 ~6.7k tokens/prompt，无未收到内容泄露；WIP 未改）。
- 实验原始数据：`experiments/results.json`、`channel_matrix.csv`、`budget_defense_matrix.csv`；重跑脚本 `backend/tools/news_channel_experiments.py`。
- 规模/上下文审计：`experiments/stability_bench.json`/`.md`（脚本 `backend/tools/news_stability_bench.py`）、`14-Agent上下文成本审计.md`。
- 100k 规模复核：`experiments/stability_bench_100k.json`/`.md`（候选查询 p50 45.6ms 有界；reader context 2.05s、tick 3.1s 为主要 100k 成本）。

## Round 2 追加

- `test_news_agent_context_cost.py`：Hosted Agent prompt 10 公开+10 私人+5 新闻（600 字）≈26,606 字符/6,677 tokens；无未收到内容泄露；`user_hosting_agent.py` WIP 未改。
- `test_news_scale_round26.py` + 10k 基准：新增未读排序索引，候选查询 p50 123.4→49.6ms，无 TEMP B-TREE；tick 积压/reader context/DB 体积见 08 §2.1。
- 压制预算 10 实跑：挡 2 放 4（攻击者成本 22.5、防守方消耗 10）；预算 65 挡 6；见 06。
- timed 世界战补假新闻/旧闻再推/销毁凭证 409：`test_world_war_timed_chain.py` 2 项。

## 代码提交

- `477614b` M1/M2：渠道策略、阅读周期、收件状态、陌生/付费/已判/自然门控；thirteen-lies/自然测试迁移。
- `0bfa0cb` M3/M5：查验延迟/结果查询/四条真实时间线；timed 世界大战链。
- `d792b11` M2.3：first/latest/hold 冲突策略。
- `6249d07` 稳定性测试、实验脚本与 01–09 验收。
- 后续文档提交见 `git log`。

## 当前结论摘要

1. 普通玩家免费全服广播已按 `3ad9da1` 关闭；免费公开 0 收件/0 订单。
2. 陌生私人转发不再直接触发紧急交易，改为接收方 10–30s 有限注意力（1–3 组/周期）；重复/不同 key 不增抽签。
3. 关注/合约/付费/自然/系统/业务仍可触达；付费不被未读私人收件吞；已判版本不重复紧急触发。
4. 查验 HTTP 接受后 6–12s 延迟完成；完成前 202 无内容；暂停/重启/幂等；四条真实订单/成交时间线。
5. 真实样本：免费公开 0 单；陌生私人 5 单（首判 34s）；联系人 3 单；付费 4 单（-30）；压制 0 单（-7.5 被拦费）；反证 0 单（-60）。
5b. 绑定压制：预算 10 挡 2 放 4（攻击者成本 22.5、防守方消耗 10），与 `floor(budget/5)` 公式一致；预算 65 可挡 6 条。
5c. 13 源联盟实跑（每源预算 5，共 65）：78 目标拦 13、放行 65；攻击者成本 341.25、防守方消耗 65；与公式行完全一致；65 收件/65 首判/52 订单/21 成交。
6. 预算公式：固定 65 在 13 人联盟 78 条下只拦 13 条（16.7%）；1%/5% 预算可全拦；不是“联盟总能压过防守方”。
7. 未完成/残余见 08/13：长期压测、kill -9、多进程、旧 support 拆分、默认 cohort 策略分配、部分世界战分支 timed 映射。
8. 独立审计代理跨 6 个 goal rounds 均 `QUOTA 429`（`history-memory`×5、`legacy-guard`×1），**外部独立审计被阻塞**；Lead 对抗性审计 **4 passed**（免费公开重复 key 0 收件/周期/订单、10 来源共享 1 周期最多读 3 组、私人转发不被压制而付费被拦仍付 25% 费、旧免费 `/news/propagate` 只到 followers）；需恢复配额或由外部审计者按 13 执行。
9. **最终全量（`3d156ac`）1307 passed / 1 skipped / 3 xfailed / 0 failed，1679.99s（27:59）**；与基线 1274/6 failed 相比合计 +33 passed（新增 27 项 + 6 个 thirteen-lies 迁移转绿），无失败/跳过/xfail 掩盖。真实库指纹未变；未 push。

## 红线

- 未回退 `3ad9da1`；未提交用户 WIP；真实库未改（见 11 指纹）；未 push。
