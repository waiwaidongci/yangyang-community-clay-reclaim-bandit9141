# 陶艺回泥站的泥料接收点与污染复核反馈的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recommend-reclaim-bin` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-clay-reclaim-bins` | `edition`、`accepted` |
| 2 | `activate-reclaim-bins` | `edition`、`epoch` |
| 3 | `bind-scale-controller` | `generation` |
| 4 | `import-clay-weighing` | `recorded` |
| 5 | `bind-scale-controller` | `generation` |
| 6 | `import-clay-weighing` | `recorded` |
| 7 | `recommend-reclaim-bin` | `selected`、`epoch` |
| 8 | `record-clay-inspection` | `recorded`、`item` |
| 9 | `import-clay-weighing` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `recommend-reclaim-bin` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `import-clay-weighing` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `recommend-reclaim-bin` | `selected` |
| 16 | `import-clay-weighing` | HTTP 409 |
| 17 | `sample-outcomes` | 业务成功 |
