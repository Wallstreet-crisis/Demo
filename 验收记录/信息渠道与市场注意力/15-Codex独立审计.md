# 第 26 轮独立审计

审计基线 628ce0e，结论为部分通过。保留普通公开与强制广播分离、延迟查验和世界大战链路。本次只提交复现与审计记录。工作树包含此前未提交的托管与 API 改动。没有调整生产规则或旧测试预期。

## 复核方法

从项目根目录在 PowerShell 执行。使用项目 conftest 的隔离库，按房间时钟推进，无在线模型调用。

```powershell
$tests = git diff --name-only 3ad9da1 628ce0e -- backend/tests | Where-Object {$_ -match '/test_.*py$'} | ForEach-Object {$_.Substring(8)}
Set-Location backend
$env:PYTHONPATH="$PWD\src;$PWD\tests"
$env:PYTHONDONTWRITEBYTECODE='1'
& E:/CondaEnvs/ifrontier/python.exe -m pytest -q -p no:cacheprovider --tb=short --show-capture=no $tests tests/test_thirteen_lies_full.py tests/test_thirteen_lies_min.py tests/test_news_public_listing.py tests/test_news_patch_inspection.py tests/test_news_claim_billing.py tests/test_news_propagation_forward.py tests/test_news_propagation_views.py tests/test_news_propagation_rooms.py
& E:/CondaEnvs/ifrontier/python.exe -m pytest -q -p no:cacheprovider --tb=short --show-capture=no -s tests/audit_codex_round26.py
```

第一组 79 passed，82.31 秒。第二组 5 failed、4 passed，13.40 秒。第二组是主动指定的诊断文件，默认 pytest 不收集，未加 xfail。前四个失败对应三个缺陷，最后一个是待确认的经济规则。修复时应把达成共识的断言转为正式回归。材料由房间夹具预置，合同、转发、推广、压制、报价、查验提交均走 HTTP。判断与结算走真实 tick。

## P0　查验计价受请求时序影响

同人同一份材料同一层。首笔检查从 0 开始的 12 个单位。第二笔在同刻另取报价并提交，或等 16 秒。第 32 秒比较账户现金和 news_mutation_progress。

| 第二笔范围 | 提交时机 | 总支出 | 累计单位 |
|---|---|---:|---:|
| [12,24) | 等首笔完成 | 3.34 | 24 |
| [12,24) | 首笔待完成 | 1.90 | 12 |
| [1,12) | 等首笔完成 | 0.95 | 12 |
| [1,12) | 首笔待完成 | 1.78 | 11，本次执行顺序 |

services/news_mutation.py:712、869–885 只读已完成进度和覆盖，精确窗口去重无法覆盖子区间。services/news_inspection.py:139–165 先写 READY 再写覆盖，并将接单时预计算的绝对值写回。infra/sqlite/news_mutation.py:218–230 直接覆盖进度。最后完成的小窗口能使累计进度倒退，异常也可能留下已揭露但未记账的结果。

先让同账户同来源查验串行，精确重试仍返回已有任务，冲突请求返回待办及重报价提示。若要并行，接单事务预留计价单位和区间，区分已付待揭露与实际可见。完成、覆盖和进度原子落盘。明确失败释放或退款。用不同完成顺序、跨版本和重启复验，不能靠取最大值修补。

## P0　单方合同绕过接收同意

test_unsigned 仅增加一份列出玩家和 bot:ret:1 为双方和必签者的 RULES 合同。没有签署、激活、关注或接收操作。相同私人转发到第 6 秒，对照为 0 个紧急判断任务、1 个阅读周期，草稿组为 1 个判断任务、0 个阅读周期。

services/news_channel_policy.py:107–187 将创建人、当事人、必签人、已签人和受邀人合并，不核验接收方实际授权和合同状态。改用接收方明确同意的关系，限定业务用途。新增单方邀请、拒签、终止、合法业务联络测试。保留私人聊天。

## P1　未读消息提前进入交易判断

test_reader 将陌生来稿阅读周期固定为 30 秒。付费原稿第 6 秒抵达，第 18 秒判断。相反的同源私人稿第 12 秒抵达，阅读任务尚未到期，却在第 18 秒写入 first_judged_at，first_read_at 仍为空。加入反稿后观察到 HOLD。对照可能下单或跳过，判据不依赖随机交易结果。

services/commonbot_materials.py:896、947–954、1176–1180 在构造上下文后把同组材料记为已判断。应在挑选和排序之前筛除只有私人候选资格且未读的稿，覆盖记录只标记实际使用的版本。确认后续真实推广不会因提前标记而丢失首次判断。正式默认群体目前仍使用 conflict_hold，另两种策略的配置能力不能证明正式房间存在分歧。

## P1　重复曝光耗尽压制预算，规则需确认

test_spent_target 先确认该机器人已经判断该版本，再买 15 的版本压制，换三个请求键向同一机器人重复推广。攻击方花 3.75，防守方支出 15，反应任务仍只有最初一次。services/news_promotion_settle.py:236 在第 366 行判断是否需要反应之前已执行压制结算。

建议保留真实受众之间的不对称消耗战。对已经判断过、同一版本且无新增服务的重复槽位先验证有效性。若允许购买重复提醒，要定义对接收者的真实效果和收费上限。测试不要把“没有下单”当成无效曝光，也不能通过退款差异给攻击者提供私人已读查询。

## 实验与未完成项

- backend/tools/news_channel_experiments.py:260–264、318–340 固定 attacker=user:alice，13 个独立来源全部由 Alice 创建和推广。输出 attackers=13。65 拦 13/78 只能说明分给 13 个来源各 5 的预算结果。不能解释为 13 个账户的协作。重跑时分别统计实际出资人、来源、收件人、重复曝光、净收益与未使用预算，比较单人拆分与多人分工。预算公式与实跑分列。
- test_world_war_timed_chain.py 覆盖了真实事实、剧情、投递、机器人判断和订单，也验证了未成交及假战报。该组通过不代表每场战争都保证成交。
- 08 的 100k 基准自报单次阅读上下文约 2.05 秒、40 项任务约 3.1 秒。此次重跑了索引及房间稳定性测试，没有复跑大型基准、小时级多房、进程强杀、多进程竞争或全量 1307 项。不可声明已通过长期运行验收。
