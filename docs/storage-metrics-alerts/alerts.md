# 告警中心技术设计

[返回设计总览](README.md) · [系统异常与外部 HTTP 告警清单](failure-sources.md) · [活动告警](screens/alerts-desktop.png) · [手动清除](screens/confirm-mobile.png) · [自动恢复](screens/recovered-mobile.png)

管理员从顶部查看仍有影响的故障。角标统计去重后的活动告警数，超过 99 显示 `99+`。查看详情不改变状态。活动列表先列错误，再列警告，同级按最近发生时间倒序。历史记录按结束时间倒序。

## 采集与恢复

业务模块在能判断请求结果的位置上报结构化事件。首次确认业务操作最终失败时立即告警。一次操作内的网络重试、重定向与备用来源先等待最终结果。只有同一配置下、同一对象的相应操作成功，才能作为恢复证据。检查独立于页面运行。没有新请求、主动取消和进程重启都不代表恢复。

| 事件与接入点 | 等级 | 结束条件 |
| --- | --- | --- |
| [媒体刮削](../../app/media/scraper.py#L295)的资料、演职员、NFO 生成或写入失败 | 警告 / 错误 | 同一目标补齐并验证，无法验证时手动清除 |
| [图片资源](../../app/media/scraper.py#L264)的查询、下载、解码、生成或落盘失败 | 警告 / 错误 | 同一图片补写校验通过，残片或无稳定目标时手动清除 |
| [TMDB](../../app/media/recognition/tmdb_client.py#L160) 鉴权、限流、网络、状态码与数据校验异常 | 警告 / 错误 | 相同接口和授权范围真实请求成功，资源缺失按目标核对 |
| 外部 HTTP 与第三方 SDK 调用错误 | 警告 / 错误 | 真实业务响应通过检查。写入、投递结果未知需人工核对 |
| 内部任务、文件系统、调度、Web 及未归类异常 | 警告 / 错误 | 可验证的持续性故障恢复后移出，其他错误手动清除 |
| [索引器搜索](../../app/services/search.py)超时 | 警告 | 同一站点 1 次真实搜索成功 |
| 索引器连接错误或认证失败 | 错误 | 同一站点 1 次真实搜索成功 |
| [下载器](../../app/downloader/client/)连接超时 | 警告 | 同一客户端连续 2 次请求成功 |
| 下载器连接错误或认证失败 | 错误 | 同一客户端连续 2 次已认证请求成功 |
| [下载任务](../../app/downloader/downloader.py)明确失败、被拒或提交结果未知 | 错误 | 核对对应任务后手动清除 |
| [MongoDB、Valkey](../../app/storage/clients.py) 连接中断、超时或认证失败 | 错误 | 对应服务连续 2 次连接探测成功 |

**等级与筛选**　部分功能降级、可选资源请求失败或暂时限流用警告。明确的任务失败、鉴权错误、写入异常、服务不可达或未知异常用错误。来源、等级与“仅外部 HTTP”可以叠加。一次季海报下载返回 503，只生成一条图片资源警告，保留 HTTP 原因。图片下载后本地落盘失败则不勾选外部 HTTP。参见[判定、接入位置和回归用例](failure-sources.md)。

**索引器**　在网络请求边界捕获超时和连接异常，避免把后续过滤或写库失败归给站点。沿用默认 120 秒、Web 搜索 1800 秒上限。[解析器](../../app/indexer/client/_base.py)目前可能把损坏的 XML 转成空列表，需单独返回协议校验结果。有效响应即使零条也算成功。缓存命中、空响应、协议错误和被同组任务取消均不计成功，不额外发起搜索。

**下载器**　在适配器将异常转成空列表或布尔值前分类。复用业务请求，故障期间无请求时每 60 秒最多发一次只读检查，如 [qBittorrent](../../app/downloader/client/qbittorrent.py) 的 `transfer_info` 和 [Transmission](../../app/downloader/client/transmission.py) 的 `get_session`。仅有客户端对象不能证明可达。

**下载任务**　在提交和任务状态回读两处判断。提交返回 `None` 时提示先核对任务列表，禁止自动重提。已接收但历史写入失败另记登记异常。轮询只记录任务进入失败状态的变化，反复读到同一失败不累加，手动清除后也不会立即重报。新一次尝试再次失败时重新告警。暂停、排队和重复任务不算下载失败。连接恢复不能清除任务错误。

**存储**　每 15 秒对当前生效的两个服务分别执行带超时的认证 `ping`，同一服务的探测不重叠。复用性能采集的连通检查。在异步客户端和[同步缓存](../../app/utils/cache_backend.py)降级返回前捕捉连接失败。业务请求遇到连接故障也重置对应成功计数。统计命令权限不足、候选连接测试失败不触发运行中服务的断连告警。

**其他模块**　新规则登记事件码、对象提取方式、等级和恢复条件。未归类的项目 ERROR、标准日志异常及线程、协程未捕获异常默认生成可手动清除的系统错误。使用模块、异常类别和稳定调用位置生成安全摘要。已结构化上报的操作跳过，普通 WARN 只接受有明确失败语义的规则。忽略告警组件自身日志和普通检索结果，后者在现有代码中也会记录为 WARN。仅保存安全模板、短显示名和受控错误码，不复制原始异常、URL、凭据、搜索词或堆栈。

**关联日志**　同一次业务操作产生告警和日志时，在日志入队处取得 `stream_id` 与 `id`，作为可选的 `log_ref` 随告警保存。点击详情中的“关联日志”时，用现有[实时日志查询](../../web/action.py#L1055)定位。进程重启、环形队列已覆盖或日志不在当前流时显示“原日志已过期”，不定位到另一条同序号日志。没有可关联记录时隐藏操作。

## 状态与并发

- **首次发生**　按来源、配置标识、对象 ID、故障类别建立唯一活动记录。HTTP 是同一条告警的通信属性，不作为额外来源重复计数。站点用索引器类型及站点 ID，任务用下载器和任务 ID，提交未确认时用本地提交 ID。恢复后复发分配新 `id`。
- **重复发生**　主进程串行更新，按故障类别和操作 ID 忽略同一次失败的重复上报。独立失败累加 `count`，更新最近时间、递增 `revision`，连续成功数归零。按发起序号处理恢复证据，早于最近失败发起的请求即使晚到也不能清除告警。
- **自动恢复**　满足表中条件即从活动移入历史，写入 `recovered` 和结束时间。若明确删除或替换了监测对象，旧连接告警以“停止监测”归档，保留真实原因。
- **手动清除**　仅限活动的手动类。二次确认后按 `id` 和 `revision` 原子校验，写入 `cleared`、操作者和结束时间。版本冲突返回业务码 `409`，重新载入后再确认。相同清除请求重放返回原结果。操作不删除下载任务、日志或历史，不提供批量清除。

例如，站点 A 与站点 B 同时超时，角标增加 2。站点 A 再次超时只更新次数。A 命中本地搜索缓存，两条仍在。A 下次真实检索成功后仅 B 留在活动列表。另一条下载写入失败的记录即使下载器连接恢复，也需核对任务后单独清除。

## 可用性与权限

遵循[每配置目录单实例](../database-storage.md)约束，在配置目录用一份私有文件 `.alerts.json` 保存活动和历史。单写入者在后台合并变更，复用 [private_file](../../app/storage/bootstrap.py) 原子替换。启动时校验并载入上次快照，连续成功数重新计算。历史保留最近 30 天、最多 1000 条。活动最多 1000 条，给两项存储故障预留位置。超限时保留已有告警并返回溢出标记。写入失败时继续使用有界内存，返回 `persistence="memory"` 并重试，重启可能丢失未落盘的变更。

四项命令都走 [POST /do](../../web/main.py)，在 [WebAction](../../web/action.py) 单列告警权限，校验同源及已登录管理员 `uid=0`。未登录、普通用户和跨站请求均不返回数量或明细。

前端 `nas-tools-web/src/api/auth.ts` 的 `checkAuth` 当前用 `get_users` 查库，改用轻量 `version` 会话探测并返回 `can_view_alerts`，沿用[本地管理员验证](../../web/backend/user.py)。运行中数据库断开时，管理员刷新后仍可访问告警。若[启动检查](../../app/runtime/lifecycle.py)失败，Web 服务尚未就绪，只能查启动日志。

## 接口草案

表单沿用 `cmd` 与 JSON 字符串 `data`，成功返回 `code=0`。服务端返回 UTC 时间。`resolution` 取 `auto` 或 `manual`，`state` 取 `active`、`recovered`、`cleared` 或 `retired`，后三者归入历史。

| 命令 | 请求数据 | 主要返回字段 |
| --- | --- | --- |
| `get_alert_summary` | `{}` | `active_count, error_count, warning_count, persistence, overflow` |
| `list_alerts` | `{"view":"active","level":"error","source":"downloader","limit":20}` | `items, next_cursor, total, level_counts, summary`。可改查 `history`，级别和来源可省略，续页带 `cursor`。级别计数按当前来源和通信筛选，顶栏摘要按全部活动告警 |
| `get_alert` | `{"id":"a17"}` | `alert`，含故障摘要、处理建议、结束时间、结束原因、操作者与可选的 `log_ref` |
| `clear_alert` | `{"id":"a17","revision":1}` | 归档后的 `alert` 和最新 `summary` |

来源 `source` 包含 `scraper`、`artwork`、`tmdb`、`integration`、`system`、`indexer`、`downloader`、`valkey`、`mongodb`。请求 `list_alerts` 可带 `external_http: true`，只列与外部 HTTP 失败相关的记录。省略时不限制通信方式。列表与详情共用 `external_http`、`stage` 和可空的 `http`。超时、TLS 等未收到响应的情况使用 `status: null` 并给出原因。详情可附安全资源标识 `resource`，避免以完整文件名、URL 或密钥作标识。

示例活动记录

```json
{
  "id": "a17", "revision": 1, "state": "active", "resolution": "manual",
  "level": "error", "source": "downloader", "target": "qBittorrent",
  "external_http": false, "stage": "submission", "http": null,
  "event": "SUBMISSION_UNKNOWN", "title": "下载提交结果未知",
  "description": "提交任务后连接中断，无法确定下载器是否已接收任务。",
  "first_at": "2026-12-31T06:25:10Z", "last_at": "2026-12-31T06:25:10Z",
  "count": 1, "advice": "先核对下载器任务列表，避免重复下载。",
  "closed_at": null, "close_reason": null, "closed_by": null
}
```

同一张季海报在三次独立刮削中均下载失败，归并后的详情如下。

```json
{
  "id": "a32", "revision": 3, "state": "active", "resolution": "auto",
  "level": "warning", "source": "artwork", "target": "剧集 #482 · 第 2 季",
  "event": "ARTWORK_FETCH_FAILED", "title": "季海报下载失败",
  "stage": "download", "resource": {"kind":"season_poster","media_id":"482","season":2},
  "external_http": true,
  "http": {"service":"TMDB 图片服务","method":"GET","status":503,"reason":"upstream_error"},
  "first_at": "2026-12-31T06:17:25Z", "last_at": "2026-12-31T06:25:17Z",
  "count": 3, "advice": "重新刮削该季，同一海报成功写入并校验通过后自动清除。"
}
```

## 验收

1. 模拟一个站点超时、其他站点取消，仅出现一条警告。缓存命中后仍在，合法零结果后转历史。
2. 交替断开 MongoDB、Valkey 和下载器，再同时断开。管理员刷新仍能看见各自故障。首次成功仍保留，第二次连续成功只清除对应连接告警。
3. 并发报告同一任务错误，验证合并计数和旧版本拒绝清除。手动清除后复发生成新记录，旧请求重放不影响新记录。
4. 模拟只读配置卷、重启、越权、跨站、日志含密钥，验证降级提示、恢复落盘、历史裁剪、拒绝访问及脱敏。
