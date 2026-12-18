# 场景 C：世界大战牌的两份独立情报实例

## 目的

同一“世界大战”世界卡由黑市卖出两份独立实例：

- 每份有自己的实例、卡、交付与（若干预权）凭证；
- 购买/激活/转卖/销毁/消费/核验/披露走服务端原子流程；
- 同 kind 异价异内容不能错配；旧请求价只作预算；并发超卖只成交一份；
- 复制正文不会复制实例、凭证、干预权或所有权；
- 库存查询不依赖 50 条收件箱窗口；MANUAL 未激活也无正文可读；
- 原持有人转卖后保留已读历史但失去独占/转售/干预权。

## 自动化证据

- `tests/test_intelligence_inventory_rights.py`
- `tests/test_news_market_quotes_purchase.py`
- `tests/test_news_market_delivery_semantics.py`
- `tests/test_news_market_legacy_adapter.py`
- 世界剧情侧另由 `tests/test_world_plot_instances.py::test_two_world_war_instances_are_independent`
  覆盖两次大战各自实例/candidate/event/card/participants/aftermath 独立、重启不吞并。

## 实跑观察

- 报价：同 kind 多报价必须用 `offer_id`/`shelf_item_id` 锁定；`price_cash` 低于服务端价返回
  409 `PRICE_ABOVE_BUDGET`，无扣款；改价旧报价 `SUPERSEDED`；过期 `OFFER_EXPIRED`。
- 并发：单实例公开报价两线程抢购 → 200 + 409 `SOLD_OUT`，仅 1 笔扣款/卡/实例。
- 交付：IMMEDIATE 仅买家收正文；MANUAL 购后 `HELD` 无正文/无凭证，库存可查，客户端 text
  被拒，激活时服务端固定文本 + 凭证；AUTO_CHAIN 无 `accept_auto_chain` 不扣款不建卡。
- 权利：两张世界大战牌各自 `wi:<instance>` 凭证，各消费一次；同键重放不重复、异键重复 409；
  一实例消费不影响另一实例。
- 转卖：买方付 4000、卖方 +4000、ledger 净 0；原持有人 inbox 保留已读正文，库存不再列出，
  历史只读无转售/干预权；新持有人可再转卖并消费。
- 销毁：取消凭证、留 `DESTROYED` 存根与收据；消费/销毁后转卖 409。
- 复制正文新卡不产生实例/凭证；收件超过 50 条后库存仍列出 2 件（含 MANUAL 未激活）；
  `verify`/`disclose` 按 rights 分离、收据仅当事人可读。

## 结果

4 新文件 **28 passed / 31.72s**；旧受影响 8 文件 **66 passed / 67.07s**；旧商店/链 3 文件迁移后
**11 passed / 19.81s**。

## 残余

- 旧前端不传 `accept_auto_chain` 时旧 AUTO_CHAIN 购买会 409（有意不静默扣款；新端点需显式同意）。
- 旧 `/news/ownership/grant` 仍可能为市场卡制造共有人；市场卡应走 inventory transfer，
  转卖会以 `CARD_COOWNED` 拒绝。
- 核验/披露是库存层回执（holder-only、rights 驱动），尚未写入统一 `news_evidence` 证据包。
- 世界干预 hook 默认写 `world_effect` 回执、不直接改新闻/事实；尚未接入真实市场反应。

## 本轮后续更新（信息经济闭环与真实市场反应）

以上“残余”中与后续实现相关的部分已更新，本文件保留为当时阶段的验收记录；以新目录
[信息经济闭环与真实市场反应](../信息经济闭环与真实市场反应/README.md) 为准：

- 世界干预不再默认写 `simulated` 回执：正式消费会执行 offer 中的可信 `world_action`，写真实世界事实、剧情实例与公开新闻；未配置/失败/模拟回执会拒绝并回滚（`00ad40d`、`919869a`）。
- 旧 `/news/ownership/grant` 已拒绝市场库存卡；`test_intelligence_inventory_rights.py` 已迁移为真实配置消费，不再依赖自定义 fake hook（`2da30c9`、`00ad40d`）。
- 真实机器人/做市商反应、系统牌引导与未成交委托/两场战争随访已由 `test_system_guidance_*`、`test_shark_cable_market_stage2.py`、`test_world_war_unfilled_order.py` 覆盖（`bed510a`、`39ac399`、`f05b323`）。
- 销毁回执仍仅持有人可验证，公开通知是玩家声明；公开可验证回执机制仍是待产品决定（见新目录 06）。
