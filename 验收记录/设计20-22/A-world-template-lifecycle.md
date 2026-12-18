# 场景 A：同一世界模板、两次导入、两个房间

## 目的

验证“导入到 A/B 两个房间的同一模板互不影响，相对时间不积压，改稿/重启不串房，
预写候选不写进房间运行时 `news`，旧房可认领，模板版本可固定”。

## 自动化证据

- `tests/test_world_template_package.py`：v2 往返、局部 ID 重映射（主卡/parent/world_v1/
  success_criteria 引用/variant.parent）、同包同场景 hash 幂等、不同包显式 replace、
  校验失败原子性、v1 兼容、默认模板、模板版本。
- `tests/test_world_template_room.py`：预写候选不影响 pending/has_variant，相对时基在房间
  快照中一次解析并持久化，重启不重算；显式 reload；旧房认领；模板版本固定。
- `tests/test_world_template_sample_a.py`：两导入、两房间、异日开局、分支结果、停房重启、
  热改隔离。
- `tests/test_world_template_api.py`：`/world-studio/*` 路由及旧 `/global/studio/news/*`
  包导入导出/旧育路由端到端。

## 实跑观察（隔离临时房）

- 同模板导入 A（2026-12-17 开局）与 B（2026-12-19 开局）：
  - A root `2026-12-17T09:00:30+00:00`；B root `2026-12-19T09:00:30+00:00`（相对时基，
    不把旧日期积压到当前时间）；同模板内容 hash 相同（`749f5f02…`）。
  - A 产出 GOOD=1/ALT=0/OLD=1；B 产出 GOOD=0/ALT=1/OLD=1（good 分支
    `COMPANY_STATE_MISMATCH`）；两房各预写候选 4 个、商店 500，runtime root 各 1。
  - 停房重启后 A/B 文本、时间、hash、商店均不变。
  - 全局热改 `scn:sample-a` 后新开 C：C 使用新卡/新时间（root `2026-12-19T09:05:00+00:00`、
    4 卡、商店 777、hash `5178a0aa…`），A/B 不变。
  - 预写候选 4 个在 tick 前存在但不计入 `has_variant`/pending；tick 只生成 root runtime
    variant 1 个，候选仍 4 个，不出现于 news；再 tick 不重复。
- 模板版本固定：发布 v1 后房间 1 固定 v1，作者改稿发布 v2 后房间 1 重启仍 v1，
  新房间 2 取 v2；两房 card id 不共享。
- 旧房认领：无快照旧房首次启动认领既有卡/运行时 variant/状态，旧式 prewritten 行迁回
  `world_card_variants`，二次重启稳定；商店/背景只从全局 scenario 迁移一次（旧房未持久化过它们）。

## 结果

模板 4 新文件 + 旧包/场景 4 文件组合：**28 passed / 42.07s**（`pytest backend/tests/test_world_package_import_export.py ... -q`）。

## 残余

旧默认 scenario 中已写入数据库的 2026-01-01 绝对日期不会自动变为相对时间；只有新导入/重新 seed
才使用相对排期。预写候选目前是候选元数据，运行时 `news_tick` 仍以主卡 text 触发。
