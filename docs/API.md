# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 按桶质量漂移复核

`POST /v1/actions/quality-drift-review`（等价别名：
`review-bin-quality-drift`、`bin-quality-drift-review`、`review-quality-drift`、
`bin-quality-drift`、`quality-drift-status`、`read-quality-drift`、
`bin-quality-review`、`drift-review` 等，均映射同一只读模型）。

请求：

```json
{"scope": "kiln-west", "at": 300, "window": 86400}
```

- `at` 为可信采集端的共同秒基准（必填）；`window` 为回看秒数，默认 86400，
  允许 1–86400；也可用 `{"from": 90, "until": 200}` 给出显式时间窗。
- 证据只计 `received <= at` 的检验；每条检验按其**原推荐单**上的发布 epoch
  （规则版本）、`clay`（泥种）和 `item`（桶）归因。换版前发出、换版后才收到的
  晚到记录仍归旧 epoch，可经 `read-feedback-timeline` 按原回执查询。

响应关键字段：`rule_version`（当前漂移规则版本，如 `quality-drift-v1`）、
`edition`/`epoch`（当前发布规则版本）、`window`、`bins[]`（当前候选名册中每只桶
一行）、`verdicts`（`桶 -> continue|observe|stop`）、`continued`/`observed`/
`stopped`。每个桶行给出 `verdict_zh`（继续/观察/停用）、`reasons`/`reason_codes`、
`current_rule.segments`（按泥种独立的合格/退回/待标计数、末尾连退数与证据清单）
以及 `legacy`（旧版本证据与风险提示，**不参与当前版本停用判定**）。

判定口径是确定性的，服务不会把选择推给值班员或仓管：

- 任一泥种在当前规则时间窗内末尾连续 **3** 张 `foreign_matter` 回单 → `stop`
  （`single_clay_consecutive_returns`）；
- 至少两个泥种各自末尾连续 **2** 张退回 → `stop`
  （`two_clays_persistent_drift`），即同桶在两种泥里都持续变差，下一车前停用；
- 出现 1–2 连退、或新规则证据稀少而旧规则存在杂质退回 → `observe`；
- 其余 → `continue`。总体退回比例（含青陶/灰陶送泥比例变化造成的混合起伏）
  从不作为停用输入。

`recommend-reclaim-bin` 在排序前读取同一复核结果，`stopped` 桶直接排除，因此
下一次推荐绝不会选中停用桶；推荐回执的持久化结果内嵌当时的 `quality_drift`
快照（桶、规则版本、分泥种证据与结论），晚到记录只追加到 `outcome`，不改写
已发出的回执。复核本身是纯读取，重复回读结果一致且不增加检验记录。

质量读数支持克（schema 1/2 的 `*_g` 字段）与十分之一克（schema 3 的 `*_dg`
字段，或在 schema 1/2 载荷中带 `unit: "0.1g"`/`"dg"` 等标记）；归一化到克后，
同一实物读数在两种记录单位下的复核结论、候选名次与选中结果一致。

