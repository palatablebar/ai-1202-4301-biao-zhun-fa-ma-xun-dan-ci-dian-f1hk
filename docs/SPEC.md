# 标准砝码询单词典接口与数据说明

计量站库管查询计量站标准砝码询单时，使用 `POST /api/match-weights`。可以在调用之前查看 `GET /healthz` 和 `GET /routes`。

## 查询契约

```json
{
  "at": 1796176800,
  "request": "replay-normal",
  "query": "配 镜面码",
  "facts": {
    "nominal_g": "10",
    "grade": "F2",
    "max_error_mg": 0.2,
    "materials": [
      "inox",
      "brass"
    ]
  },
  "limit": 6
}
```

`request` 是同一身份下的幂等键。`at` 使用 UTC Unix 秒，省略时取当前时间。`limit` 范围为 1 至 20。已验证身份可通过 `follows` 指向自己的上一条请求，查询词「还有呢」会沿用原问题，并读取当前词典、目录与授权。相同请求键不能用于不同的输入。批量查询发送到 `POST /api/match-weights/batch`，请求体为 `{"queries":[...]}`，最多 24 条，整批使用同一个发布版号。

| 请求字段 | JSON 类型 | 示例 |
|---|---|---|
| `nominal_g` | 字符串 | `"10"` |
| `grade` | 字符串 | `"F2"` |
| `max_error_mg` | 数值 | `0.2` |
| `materials` | 字符串数组 | `["inox", "brass"]` |

查询也接受 ` 等级=值`，可直接提供 `grade`。同一字段在两处给值时必须一致。

## 同号复核（recheck）

库管从现有询单入口复核已签发单子时，直接用同一身份下的同一个 `request` 键再次调用 `POST /api/match-weights` 即可；`POST /api/recheck` 与 CLI `python3 -m massmatch recheck --input 文件` 是同一流程的别名，请求结构与查询契约完全相同。相同请求键仍不能用于不同输入，否则返回 `REQUEST_ID_CONFLICT`。

同号重试按“复核”处理，而不是覆盖原单：

- **归档只追加**：每次签发与复核都在回执台账中追加一个 `attempt`（首次为 1）。换版发布或回退之后的同号重试生成新的复核回执，**不改写 `attempt=1` 的原归档回执**；`served_requests` 只保存该请求号的最新当前回执，供幂等守卫与运营对账使用。可用 `Desk.archived_receipt(request, actor)` 取原回执、`Desk.receipt_history(request, actor)` 取全部复核批次。
- **锚定稳定合并排位**：以原归档回执 `rows` 的键序为骨架。本轮仍合格的旧件严格保持归档时的相对次序；目录新补进且本轮裁决合格的候选，按当前业务裁决位次逐件插入到“第一个位次更差的骨架旧件”之前（比全部骨架都优则落到队首），因此更合适的新件不会被旧排位漏掉，旧件之间也不会被整单重排打乱。合并结果是当前全部合格候选的一个排列，最后才按 `limit` 截取并赋予 `rank`。
- **失效旧件不占槽位**：原单中的砝码若已被实时 `block` 停用、被增量撤单/回退保留标记撤回、或因 `access`/发布受众收紧而收权，则在复核合并前剔除，不放行、不进入合并序列，也不占用 `limit` 推荐排位；后续合格候选自然补位。剔除原因记录为 `WEIGHT_DISABLED`、`RECORD_WITHDRAWN`、`AUTHORITY_REVOKED`、`CATALOG_SCOPE_REVOKED`、`RECORD_OUT_OF_WINDOW` 或裁决原因。
- **不变性**：目录、事件与询单时点（请求 `at`）都没变时，同号重试的行排位、`metrics` 与 `retrieval_paths`（各倒排通道召回计数）与首次签发完全一致，响应信封逐字相同；合并证据（`carried`/`dropped`/`inserted`/`order`）仍随复核回执持久化。
- 当合并相对标准重排发生实质变化（存在失效剔除或合并次序不同于标准裁决次序）时，响应额外携带 `recheck` 段：`mode` 固定为 `anchor-stable-merge`，并给出 `attempt`、`archived_edition`、`order`、`carried`、`dropped`、`inserted` 与 `changed`。

## 写入和发布

| 路由 | 关键字段 | 处理 |
|---|---|---|
| `POST /api/import` | `batch`, `rows` | 暂存待发布记录，返回通过数与隔离行。 |
| `POST /api/publish` | `expected`, `batch` 或 `aliases` | 对发布头做版本比较，生成新快照。 |
| `POST /api/rollback` | `expected`, `target` | 保留持续撤回标记与缩小后的授权范围。 |
| `POST /api/signals` | `event`, `target`, `kind`, `revision`, `at`, `data` | 按目标修订号写入实时事件，重试使用原事件键。 |
| `GET /api/state` | 操作员身份 | 查看版本历史和近期响应汇总。 |

发布响应的 `impact` 下用 `calibration_coverage` 展示本版业务目录。运行状态的 `traffic.certificate_freshness` 汇总近期查询中实际出具的结果和拒绝原因。

来源行具有 `key`、`revision`、`label`、`body`、`market`、`group`、`opens`、`closes`、`audience`、`tags` 和领域专用的 `fields`。词典条目包括 `term`、`target`、`locale`、`from`、`until` 与 `priority`。增量撤单只提交 `key`、`revision` 和 `withdraw: true`。时间窗口采用左闭右开。

## 检索与响应

本服务使用 `按字段加权的 BM25F` 文本检索和 `prefix` 辅助路径。每路先确定名次，再加总 `1 / (28 + rank)`。无权限和已停用记录不进入倒排集合。授权变动以当前时间和请求时间中较晚的时间核验，特征观测仍读取请求时点。每个返回结果附业务判定理由、来源和对象修订号。`metrics.considered` 等于 `eligible + withheld`，`rendered` 受结果数量上限约束。

`status=insufficient_evidence` 表示没有可返回的业务结果。常见请求错误包括 `OBJECT_REQUIRED`、`REQUEST_ID_CONFLICT`、`EDITION_ADVANCED`。写请求和读取发布状态要求配置的操作员令牌，匿名查询只能使用读者权限，不能承接其他查询的会话上下文。
