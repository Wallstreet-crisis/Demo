# 场景 E：鲨鱼咬断光缆

## 目的

把“真实施工原因 → 维修工单 → 部分通知 → 玩家改稿‘鲨鱼’ → 独立反证 → 官方公开公告”
放在同一房间内，验证各层信息彼此分离，实际历史不被流言篡改；只实现已有条件的部分，
不伪造市场反应或完整交易结果。

## 自动化证据

1. `tests/test_shark_cable_acceptance.py`（本轮新增综合场景，**1 passed / 4.33s**）。
2. `tests/test_intelligence_delivery.py`（工单→居民部分→公开广播、四时间、观察者权限、
   重复/重启幂等；6 项，含 `test_construction_outage_delivery_chain_and_observer_visibility`）。
3. 支撑：`tests/test_world_plot_bankruptcy.py` 的失败替代/真实事实校验；
   `tests/test_news_mutation_billing.py` 的计费/权限；`tests/test_news_evidence*` 的证据包语义。

## 综合场景步骤与断言（`test_shark_cable_acceptance.py`）

房间隔离；Alice 有 10 万现金账户；世界事实 `world:harbor:outage` 记录为 `OUTAGE`，
attributes 含 `cause=construction`、site、reported_by=maintenance；未公开
（`get_fact_state(... audience="internal") == "UNDISCLOSED"`）。

1. **T=100 工单**：计划步骤 `work-order-to-repair` 私投给 `user:maint-1`、`user:maint-2`
   及 1 名 life-position 候补普通玩家（本跑为 Bob 或 Alice 之一；由实际选择结果断言）。
   工单文本为真实施工原因；未进入公共 feed，未公开广播。
2. **T=160 部分通知**：`residents-partial` 私投 Alice/Bob（工单候补是否收到工单按实际候选兼容）；
   公共公告仍未广播。
3. **T=200 改稿“鲨鱼”**：Alice 以部分通知为父版，经
   `mutate_variant_charged` / 计费服务改为
   `Shark bit the east branch cable at Harbor 7; repair underway.`；
   可见主张 `direction=DOWN, impact_map={AAA:DOWN}, claim_text=鲨鱼咬断光缆，抢修中`。
   服务端计算 `edit_units>0`、`depth=1`、`cost_cash>0`（本场景显式配置线性小额费率，
   避免演示用指数默认值掩盖账单可读性）；原稿、原收件、世界事实不变；改稿不自动广播。
4. **T=205 传播**：Alice 仅把改稿定向转发给 Carol；Carol 收改稿与公开通知，不收原部分通知；
   Bob 不收改稿。
5. **T=210 反证**：独立来源 `scn:harbor:inspection` 发出 `Independent cable inspection:
   cut marks match mechanical excavation; no shark bite evidence found at Harbor 7.`，
   分别投递给 Alice/Bob；不进入公共 feed，也不发给 Carol。
6. **T=340 公开公告**：投递计划完成，公共 feed 只有原公开版本
   `Public notice: east branch cable damaged at Harbor 7; repair ETA 40 minutes; main trunks intact.`，
   仅广播一次；改稿与反证均未被广播；步骤状态 `COMPLETED`。
7. **权限/历史**：Carol 可读改稿，Bob 不可读；`dispatcher` 不可读工单；世界事实记录数、
   attributes（construction）、公司状态均未被改稿/反证/公告改动；Alice/Bob 已持有原稿与反证；
   公共公告不改变实际历史。
8. **机器人**：`get_variant_context` 不含 `truth_payload_json`/`truth_payload`；用
   `build_reader_view` + `build_reader_signal` 在真实引擎上得到 `source_group=scn:harbor:residents`、
   AAA 方向为负、`visible_claim_text=鲨鱼咬断光缆，抢修中`。
9. **调查/证据包**：`NewsEvidenceService.build_pack("user:alice", items=[原部分通知, 独立巡检])`
   成功、两独立 source_group；Alice 可读；Bob 读该包被拒绝（未披露）。
10. **不伪造**：AAA 无成交、Alice 无订单；没有为鲨鱼流言或公告生成市场交易/价格反应。

## 结果

PASS（1 passed / 4.33s）。D 投递批次含工单/部分/公开、四时间、候补/流拍、观察者视图与
重启幂等共 19 passed / 25.49s（含其他剧情与破产用例）。

## 明确未实现 / 残余

- 真实市场反应、价格/成交/持仓变化、合约赔付和完整交易结果没有因鲨鱼流言自动发生；
  本场景只证明信息层/事实层/投递/改写/证据彼此隔离。
- “调查”采用独立巡检情报 + 证据包 + 访问权限表达，不是正式司法调查/裁决结构。
- 反证与改稿的传播通过定向投递/转发演示；未做自动扩散、热度算法或公共撤回。
- 旧 `news_evidence` 对“卡主读任意 variant”的兼容边界仍在（见场景 D 残余）；
  本场景的改稿作者与持有人均为 Alice，反证为独立卡，因此未触及该旧边界。
