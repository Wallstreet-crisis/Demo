# P7 信息经济性能基准报告

- 生成时间：2026-12-17T13:03:12.399647+00:00
- Git HEAD：`d790fdc`；Python 3.11.15；SQLite 3.51.2
- 输出目录：`E:\GitClone\Demo\pytest-tmp-check\perf-design23`；房间数据库均在 `E:\GitClone\Demo\pytest-tmp-check\perf-design23/rooms/`
- 方法：真实隔离 SQLite 房间 + 真实服务 + 离线确定性 adapter；无模型、无网络、未触碰 `backend/data`。读操作为 1 次带 SQL/行数/EXPLAIN 探针 + 其余纯计时重复；写操作为 1 次带探针运行（wall_i）。

## 1. 认证调度与列表查询

N 个真实案件（NO_OBJECTION / PERIODIC），离线确定性 adapter；`wall_i` 为带 SQL/行数探针的单次写运行，读操作 wall 为纯计时中位数。

| 规模 | 工作负载 | wall median | wall_i | SQL(SELECT/all) | rows fetched | rows examined* | 全表扫描* | 结果大小 | 结果摘要 | 只读不变 |
|---|---|---|---|---|---|---|---|---|---|---|
| 500 | tick_idle | 175.8ms | 175.8ms | 512/512 | 1335 | 1335 | attestation_adapter_calls×2 | 0.3KB | - | yes |
| 500 | tick_due_pass | 2.17s | 2.17s | 2512/5012 | 2335 | 2335 | attestation_adapter_calls×2 | 73.5KB | - | yes |
| 500 | tick_repeat | 312.7ms | 312.7ms | 1012/1012 | 1835 | 1835 | attestation_adapter_calls×2 | 0.3KB | - | yes |
| 500 | list_cases | 124.3ms | 124.3ms | 11/11 | 1334 | 1334 | attestation_cases×1(500r) | 410.5KB | - | yes |
| 500 | get_case | 8.1ms | 8.1ms | 20/20 | 1460 | 1460 | - | 5.8KB | - | yes |
| 500 | list_claims | 3.7ms | 3.7ms | 14/14 | 1044 | 1044 | - | 1.5KB | - | yes |
| 500 | list_services | 5.4ms | 5.4ms | 15/15 | 836 | 836 | - | 1.5KB | - | yes |
| 500 | tick_due_periodic | 4.73s | 4.73s | 5512/12012 | 4835 | 4835 | attestation_adapter_calls×2 | 102.3KB | - | yes |
| 500 | tick_repeat_periodic | 311.3ms | 311.3ms | 1012/1012 | 1835 | 2833 | attestation_adapter_calls×2(500r) | 0.3KB | - | yes |
| 500 | tick_few_due | 209.8ms | 209.8ms | 562/627 | 1370 | 1370 | attestation_adapter_calls×2 | 1.3KB | - | yes |
| 1000 | tick_idle | 317.9ms | 317.9ms | 1012/1012 | 1835 | 1835 | attestation_adapter_calls×2 | 0.3KB | - | yes |
| 1000 | tick_due_pass | 4.20s | 4.20s | 5012/10012 | 3835 | 3835 | attestation_adapter_calls×2 | 146.7KB | - | yes |
| 1000 | tick_repeat | 552.0ms | 552.0ms | 2012/2012 | 2835 | 2835 | attestation_adapter_calls×2 | 0.3KB | - | yes |
| 1000 | list_cases | 262.4ms | 262.4ms | 11/11 | 1834 | 1834 | attestation_cases×1(1000r) | 821.2KB | - | yes |
| 1000 | get_case | 7.1ms | 7.1ms | 20/20 | 1460 | 1460 | - | 5.8KB | - | yes |
| 1000 | list_claims | 4.5ms | 4.5ms | 14/14 | 1044 | 1044 | - | 1.5KB | - | yes |
| 1000 | list_services | 4.4ms | 4.4ms | 15/15 | 836 | 836 | - | 1.5KB | - | yes |
| 1000 | tick_due_periodic | 8.88s | 8.88s | 11012/24012 | 8835 | 8835 | attestation_adapter_calls×2 | 204.4KB | - | yes |
| 1000 | tick_repeat_periodic | 1.07s | 1.07s | 2012/2012 | 2835 | 4833 | attestation_adapter_calls×2(1000r) | 0.3KB | - | yes |
| 1000 | tick_few_due | 799.4ms | 799.4ms | 1062/1127 | 1870 | 1870 | attestation_adapter_calls×2 | 1.3KB | - | yes |

**检查项**

- [PASS] idle tick issues nothing and calls no adapter — `attest-noobj-500` {'claims_delta': 0, 'adapter_calls_delta': 0}
- [PASS] all-due no-objection tick issues N DEFAULT_PASS claims with 0 adapter calls — `attest-noobj-500` {'new_claims': 500, 'new_adapter_calls': 0, 'expected_claims': 500}
- [PASS] repeated due tick adds no claim and no adapter call — `attest-noobj-500` {'new_claims': 0, 'new_adapter_calls': 0}
- [PASS] periodic due tick issues N report claims and N adapter calls — `attest-periodic-500` {'new_claims': 500, 'new_adapter_calls': 500, 'expected': 500}
- [PASS] repeated periodic tick adds no claim and no adapter call — `attest-periodic-500` {'new_claims': 0, 'new_adapter_calls': 0}
- [PASS] few-due tick runs adapters only for the due cases — `attest-fewdue-500` {'new_claims': 5, 'new_adapter_calls': 5, 'expected_due': 5}
- [PASS] idle tick issues nothing and calls no adapter — `attest-noobj-1000` {'claims_delta': 0, 'adapter_calls_delta': 0}
- [PASS] all-due no-objection tick issues N DEFAULT_PASS claims with 0 adapter calls — `attest-noobj-1000` {'new_claims': 1000, 'new_adapter_calls': 0, 'expected_claims': 1000}
- [PASS] repeated due tick adds no claim and no adapter call — `attest-noobj-1000` {'new_claims': 0, 'new_adapter_calls': 0}
- [PASS] periodic due tick issues N report claims and N adapter calls — `attest-periodic-1000` {'new_claims': 1000, 'new_adapter_calls': 1000, 'expected': 1000}
- [PASS] repeated periodic tick adds no claim and no adapter call — `attest-periodic-1000` {'new_claims': 0, 'new_adapter_calls': 0}
- [PASS] few-due tick runs adapters only for the due cases — `attest-fewdue-1000` {'new_claims': 5, 'new_adapter_calls': 5, 'expected_due': 5}

## 7. 结构复审（行数 / 超长文件 / 直接循环依赖）

源码 54 个文件合计 27586 行；测试/夹具 20 个文件合计 13485 行。超过 1200 行的文件：{'services/contracts.py': 1595, 'test_fact_verification.py': 1210}。services 内直接双向 import：未发现。

| 文件 | 行数 |
|---|---|
| services/contracts.py | 1595 |
| services/world_facts.py | 901 |
| services/credit_history.py | 866 |
| infra/sqlite/news_evidence.py | 786 |
| services/news_evidence_records.py | 746 |
| services/attestation_service_schedule.py | 697 |
| services/attestation_contract_refs.py | 692 |
| services/attestation_reference.py | 689 |
| services/fact_verification_rights_assets.py | 688 |
| services/evidence_sources.py | 678 |
| services/credit_history_views.py | 675 |
| infra/sqlite/attestations.py | 670 |
| services/news_evidence.py | 666 |
| services/credit_history_contracts.py | 660 |
| services/attestation_service_challenges.py | 624 |
| services/fact_verification_news_company.py | 611 |
| services/attestation_registry_statements.py | 601 |
| services/credit_history_collect.py | 601 |
| services/news_evidence_news.py | 598 |
| infra/sqlite/credit_history_read.py | 592 |
| services/news_evidence_case_adapter.py | 563 |
| services/attestation_registry_cases.py | 559 |
| services/attestation_service_review.py | 533 |
| services/news_evidence_retrieval.py | 505 |
| services/attestation_registry_terms.py | 497 |
| services/attestation_adapters.py | 493 |
| services/news_evidence_trace.py | 487 |
| services/contract_rules.py | 486 |
| services/evidence_primitives.py | 466 |
| services/fact_verification.py | 466 |
| services/attestation_registry_quotes.py | 453 |
| services/attestation_registry_core.py | 447 |
| services/attestation_service_finance.py | 435 |
| services/credit_history_core.py | 430 |
| services/fact_verification_plugins.py | 427 |
| services/attestation_registry_materials.py | 420 |
| services/world_facts_views.py | 412 |
| services/credit_history_summary.py | 410 |
| services/attestation_registry_common.py | 387 |
| services/news_evidence_contracts.py | 377 |
| services/fact_verification_accounts.py | 370 |
| services/fact_verification_contracts.py | 356 |
| services/fact_verification_core.py | 348 |
| services/credit_history_guarantees.py | 304 |
| services/attestation_service_adapter.py | 299 |
| services/news_evidence_disclosure.py | 284 |
| services/attestation_registry_finance.py | 279 |
| services/news_evidence_primitives.py | 266 |
| infra/sqlite/schema.py | 259 |
| services/attestation_registry_views.py | 254 |
| services/attestation_registry.py | 241 |
| services/news_evidence_support.py | 210 |
| services/attestation_services.py | 131 |
| services/news_evidence_sources.py | 96 |
| test_fact_verification.py | 1210 |
| test_information_economy_performance.py | 1161 |
| test_credit_history.py | 997 |
| test_attestation_contract_reference_security.py | 967 |
| test_fact_verification_plugins.py | 918 |
| test_news_evidence.py | 859 |
| test_news_evidence_integration.py | 810 |
| test_attestation_core.py | 791 |
| test_attestation_contract_reference.py | 762 |
| test_world_facts_scenarios.py | 703 |
| test_attestation_challenges.py | 692 |
| test_attestation_modes.py | 667 |
| test_attestation_world_initialization.py | 479 |
| credit_history_fixture.py | 437 |
| test_world_facts_model.py | 411 |
| test_attestation_contract_reference_compat.py | 362 |
| world_facts_test_support.py | 347 |
| test_credit_history_guarantees.py | 343 |
| attestation_fixture.py | 298 |
| attestation_contract_reference_support.py | 271 |
