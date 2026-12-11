# 共享厨房的炉具负载和备餐工位的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rank-kitchen-prep-hedges` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-kitchen-utility-capacity` | `accepted` |
| 2 | `publish-kitchen-prep-capacity` | `version` |
| 3 | `measure-kitchen-furnace-load` | `revision`、`incident_count` |
| 4 | `rank-kitchen-prep-hedges` | `status`、`revision` |
| 5 | `measure-kitchen-furnace-load` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-preparation-slots` | HTTP 409 |
| 8 | `rank-kitchen-prep-hedges` | `status`、`options` |
| 9 | `measure-kitchen-furnace-load` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `rank-kitchen-prep-hedges` | `status`、`revision` |
| 12 | `release-preparation-slots` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |
| 14 | `diagnose-incidents` | `incident_count` |

## 补电名册

补电资格与换班见[补电名册](COMPENSATION.md)。最小闭环：

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `check-compensation-eligibility` | `stalls[].outside_seconds`、`eligible` |
| 2 | `publish-compensation-roster` | `published.moved`、`blocking_caps`、`savings_today` |
| 3 | `redeem-compensation-shift` | `receipt`、`stamp` |
| 4 | `inspect-compensation-receipt` | `transfers`、`roster_version` |
| 5 | `correct-power-roster` | `version`、`published.moved` |
