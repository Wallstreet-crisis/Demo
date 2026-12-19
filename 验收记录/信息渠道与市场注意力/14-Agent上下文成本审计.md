# 14 Hosted Agent 公开/私人上下文成本审计（只读）

> 依据：`backend/src/ifrontier/services/user_hosting_agent.py`（**用户 WIP，未修改**）、`news_reader_context.py`、`backend/tests/test_news_agent_context_cost.py`（新增只读审计，1 passed / 7.66s）。  
> 目的：回答 B 项“Agent 公开/私人上下文成本审计”，给出真实 prompt 字符/token 测量与隐私边界；不改变 WIP 行为。

## 1. 测量方法

- 真实 `TimedRoomEnv` 房间；Alice 收 6 条 600 字符 inbox 新闻；Bob 另有 1 条 600 字符 **未被 Alice 收到** 的新闻（哨兵 `BOB-SECRET-NEWS`）。
- 假 `UserCapabilityFacade` 返回 10 条 600 字符公开消息、10 条 600 字符私人消息、1 个合约、1 条成交、1 个持仓；假 `LlmClient` 捕获真实 `system/user` prompt；
- `UserHostingAgent.tick()` 走真实 `tick` 逻辑（含 hosting context 读写、技能注册、日志）；实际 LLM 调用被假对象截获，无网络。
- 对照：真实 `news_reader_context.build_reader_context` 的 400 token 预算。

## 2. 实测结果（当前 WIP 行为）

| 指标 | 值 |
| --- | ---: |
| `system` 字符 | 2,201 |
| `user` 字符（含 observation JSON） | 24,405 |
| 合计字符 | 26,606 |
| 估算 tokens（`news_reader_context.estimate_tokens`） | **6,677** |
| prompt 中公开消息条数 | 10（每条 600 字符全文） |
| prompt 中私人消息条数 | 10（每条 600 字符全文） |
| prompt 中 inbox 新闻条数 | 5（每条 600 字符全文） |
| 未收到的 Bob 新闻是否泄露 | **否**（`BOB-SECRET-NEWS` 不在 prompt） |
| 对照：bot `news_reader_context` | `tokens_used=41 / budget=400`（空收件时），有材料时仍受 400 上限约束（见 `test_news_reader_context.py`） |

## 3. 发现

1. **Hosted Agent prompt 没有 token/字符预算，也没有对消息/新闻正文截断**：虽然 `last_obs_digest` 只取 5 条并对新闻截 120 字，但实际 `user_content` 发送的是完整 `observation` JSON（10 公开 + 10 私人 + 5 新闻全文）。600 字符样例已约 **6.7k tokens**；消息长度/数量增大时线性增长。`system` 含完整技能 JSON（约 1.7k 字符），每 tick 重复。
2. **公开/私人边界正确**：只通过 `UserCapabilityFacade` 获取用户本人可见消息；未收到的 Bob 私信/新闻不进入 prompt；未发现隐藏真值或他人私人线程注入（本测试覆盖一条哨兵）。
3. **其他可增长字段**：`account_snapshot.positions` 全量（未按 5 个持仓截断）、`my_contracts` up to 10、`market_quotes` up to 12、`market_activity` 3×5；当前样例较小，但大量持仓/合约/消息会放大 prompt。
4. **对比 bot 阅读上下文**：bot `news_reader_context` 有 400 token 硬预算、2 组/1 记忆硬上限、冲突组全有或全无；hosted agent 走另一套 prompt，无等价预算。两套框架本身合理（用户托管 Agent 需要聊天/合约），但成本控制不对称。

## 4. 建议（需产品/用户确认后再改 WIP）

- 在 `UserHostingAgent.tick` 发送 prompt 前增加 **显式预算**（如 ≤4,000 tokens）：对 `recent_public_messages`/`recent_private_messages` 各截 5 条、每条 120–200 字符；`recent_news` 5 条 × 120 字符（与 digest 一致）；`positions` 取前 5–8 个持仓；`market_activity` 保留 3×5。
- 保留 `BOB-SECRET` 类隔离测试；确保只通过 facade 读取；不要把 `last_results` 的全量工具返回永久累积进 `ctx`。
- 可选：把 `system` 技能 JSON 压缩为名称/参数摘要（当前每 tick 重复约 1.7k 字符）。
- 本轮**未修改** `user_hosting_agent.py`（用户 WIP）；上述为审计发现与建议，交用户/产品决定。

## 5. 复跑

```powershell
& E:\GitClone\Demo\pytest-tmp-check\run-pytest.cmd `
  backend/tests/test_news_agent_context_cost.py -q -s -p no:cacheprovider --tb=short
```

输出 `AGENT_CONTEXT_AUDIT` / `READER_CONTEXT_AUDIT` 两行 JSON，便于纳入后续对比。
