# 场景 B：企业破产后的剧情守卫与真实清算替代

## 目的

已 `EXITED` 的企业不再靠普通经营/利好剧情“复活”或误导读者；有显式失败结局时只发失败版本，
无显式结局时静默压制；旧闻、追责、清算说明、带显式条件/豁免的替代仍可发；清算替代必须指向
真实清算事实，不伪造新事实；无关企业正常。

## 自动化证据

`tests/test_world_plot_bankruptcy.py`（5 项，D 批次 19 passed / 25.49s 的一部分）与
`tests/test_world_plot_instances.py`（8 项）。

关键用例：

1. `test_exited_issuer_blocks_routine_earnings_and_ordinary_operating_reports`
   - AAA 标记 `EXITED` 后，无显式条件的 EARNINGS 走 `failure_outcome`：只发 ALT，不产生利好成功版。
   - 普通经营 MAJOR_EVENT 静默 `SUPPRESSED(reason=ISSUER_EXITED)`。
   - 旧闻（`retrospective` tag）、追责（`report_semantics`）、清算说明（显式 `company_state=EXITED`
     或豁免 tag）、替代报道、宏观卡（AAA+BBB，BBB 仍 OPERATING）、BBB 自身 EARNINGS 均照发。
   - `company_history`、`world_fact_records`、账户、合约、成交、持仓均未因拦截被改动。
2. `test_exited_issuer_candidate_substitutes_real_liquidation_fact`
   - candidate `company_not_exited` 校验失败 → `SUBSTITUTED`，`substitute_record_id` 指向真实
     清算事实版本，无新造假事实。
3. `test_reverse_variant_does_not_count_as_success_broadcast_or_start_window`
   - 只广播反向改稿时旧兼容字段 `card_was_broadcast=True`，但精确成功判定为 false、
     `success_variant_broadcast_at=None`；依赖成功广播的后续节点不放行，原成功版真实广播后才放行。

## 结果

PASS。企业破产后普通利好/经营节点未发出；替代与历史/实际状态保持一致；反向改稿不能冒充成功。

## 残余

- 未新增通用 DSL 原语；宏观“全标的 EXITED 才拦截”规则保持不变。
- 旧 `card_was_broadcast` 兼容字段保留，但不再作为公告/成功广播证据；读取方应使用
  `report_publication_state`/`card_was_successfully_broadcast`。
- 未实现真实市场反应或交易结果；破产后的公司/市场联动仍为后续产品范围。
