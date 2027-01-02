# 存储性能与缓存内存设计

[返回设计总览](README.md) · [缓存管理](screens/cache-desktop.png) · [Valkey 指标](screens/valkey-desktop.png) · [MongoDB 指标](screens/mongodb-desktop.png)

页面需要回答三个问题。当前应用缓存占了多少内存，哪一组最多？服务变慢时，负载和耗时是否一起变化？读数缺失是连接故障、权限限制，还是暂时没有请求？

## 缓存内存为何缺失

后端基线为 `2824b0c`。从 [get_system_cache_info](../../web/action.py#L4844) 进入 [cache_info](../../app/utils/system_cache.py#L42)，普通缓存通过 [cache_memory_info](../../app/utils/cache_memory.py) 优先使用对象的 `memory_info()`，识别缓存也调用同一个存储实现。[CacheStore.memory_info](../../app/utils/cache_backend.py#L198) 遍历键计数后固定返回 `memory_bytes: 0`，未获取 Valkey 实际分配的内存。另两个字段 `bytes`、`store_bytes` 为空，不能替代内存值。

前端 v4 基线 `45db5a0` 的 `src/components/CacheManagement.vue` 已有合计、分组和明细三处展示。它允许非负数，所以固定的零会以有效值通过校验。任一行缺值又会让相应分组及总计变成未知。需要同时调整采集和聚合，无法靠修改显示单位解决。

### 两个数值分别说明什么

| 页面字段 | 统计范围 | 设计图示例 |
| --- | --- | --- |
| 应用缓存内存 | 当前配置前缀、当前缓存世代、管理页登记的缓存条目，含键和值占用及单键开销 | 约 186.40 MiB，12,486 条 |
| 实例已用内存 | 内置 Valkey 的 `used_memory`，包含其他键、辅助结构及服务开销 | 238.60 MiB，未设上限 |

管理页和指标页共用同一份应用缓存快照。两种读数的范围、采样时刻不同，不能相加，也不把差值标为浪费。实例内存与操作系统 RSS 分开。外部 Valkey 可能共享，遵循[独立前缀约束](../../ARCHITECTURE_MIGRATION.md#L104)，首版仅展示应用缓存、条数、采样时间和连接延迟，不读取跨租户实例统计。实例图位置改为连接延迟趋势，卡片说明“外部服务仅统计当前应用”。

### 采集算法

1. **限定范围。** 将[管理清单](../../app/utils/system_cache.py#L28)的每一项映射到实际存储命名空间，只纳入清单对应的物理键。用当前 `STORE._base` 发起一次分批 `SCAN MATCH`，对返回键再次做精确前缀和结构校验。普通项匹配 `<namespace>:<digest>`，四层 [V3 缓存](../../app/utils/cache_atomic.py#L188) 仅匹配 `<namespace>:atomic:entry:<digest>`。排除旧世代、租约、排名、计数、探测键及暂存数据。同一物理键只归入一项，分组别名不重复累加。
2. **有限抽样。** 同一时刻仅一个后台任务。建议每批 `COUNT 500`，按命名空间用蓄水池抽样保留至多 128 个唯一键，小组全量。对本轮返回的键去重，达到去重内存预算（建议 16 MiB）或总时限（建议 30 秒）时终止，保留上次完整结果并标记过期。遍历到游标 0 才视作完成，空批次继续遍历。并发写入会影响观测，结果标记估算。[Valkey SCAN 说明](https://valkey.io/commands/scan/)
3. **读取内存。** 样本分批走非事务 pipeline，每批最多 64 个 `MEMORY USAGE key`，只读取字节数。键已过期时跳过，权限拒绝立即停止该命令，不能读取值、反序列化业务对象或将长度冒充内存。复杂类型保留默认内部采样。该命令的空返回表示键不存在。[Valkey MEMORY USAGE 说明](https://valkey.io/commands/memory-usage/)
4. **按项估算。** 一项扫描到 N 个唯一键，抽样后明确已消失 D 个，有效样本 S 个。全量读取成功直接求和。抽样时按 `round((N − D) × 样本字节和 / S)` 计算，返回采样时有效条数 `N − D`。S 为零且仍有未核实的键时返回未知。只有扫描确认空或全部键均确认消失才返回 `0 B`。命令出错的项整项标为未知，不将异常当过期。
5. **发布快照。** 以同一时间戳和世代发布条目、分组、应用总计。换连接、恢复备份、清理缓存后使对应快照失效，抛弃迟到的旧任务。成功结果复用 5 分钟，管理页访问或可见时过期再后台重算，手动刷新至少间隔 30 秒，同步合并多个浏览器的请求。无人查看时不周期扫描。首页首次获取立即返回“统计中”，完成后替换。已知空与未加载不能复用同一个零值。

保持 [PersistentCache.__len__](../../app/utils/persistent_cache.py#L148)、[清理前计数](../../app/utils/system_cache.py) 的轻量计数路径。把内存统计放入独立采集任务，拆出只读元数据构建函数，避免快照接口再次逐项扫描或长时间持有业务缓存锁。移除硬编码的假零，纯计数路径不提供内存时返回 `null`。

### 缺值和过期

| 情况 | 显示与交互 |
| --- | --- |
| 一组内只有部分项可读 | 合计改成“已统计内存”，显示已知小计与缺失项数。保留其他组，隐藏分布百分比。例图中缺 48.20 MiB 的作品详情，显示已统计 138.20 MiB。[手机图](screens/partial-mobile.png) |
| 非空但未取得样本 | 行显示“— 未采到样本”。所有非空项都未知时，汇总也显示“—”。提供重新统计 |
| `MEMORY USAGE` 被拒 | 提示“当前账号缺少内存统计权限”，保留条数、有效期及其余可读统计。不误报断连 |
| 已知全空 | 0 条、0 B，隐藏占比，提示“暂无缓存” |
| 请求超时或断连 | 管理页可保留上次值，明确标注时间和过期状态。性能页实时值改为“—”，图在最后一笔有效数据处停止。仅真实断连显示“查看告警” |

## 性能指标口径

采集与页面刷新分离。建议在 [应用运行循环](../../app/runtime/lifecycle.py) 启动共享采集器，复用 [异步客户端](../../app/storage/clients.py)。两个服务独立超时，避免一个等待拖慢另一个。每 15 秒复用一次带认证的连接探测，采用单调时钟计量请求往返毫秒数，覆盖应用到服务的网络与等待时间。连接失败交给[告警规则](alerts.md)，权限错误只影响对应字段。采集任务不得进入普通告警日志兜底形成循环。

### Valkey

内置实例每 15 秒读取 `INFO memory clients stats server` 的白名单字段，避免原样透传服务信息。字段含义参照 [Valkey INFO](https://valkey.io/commands/info/)。

| 指标 | 取值与边界 |
| --- | --- |
| 实例内存趋势、峰值、上限 | `used_memory`、`used_memory_peak`、`maxmemory`。上限为 0 显示“未设置内存上限”，不画比例。[内置配置](../../docker/valkey.conf) 的 AOF 重写阈值不参与计算 |
| 实例命令吞吐量 | 相邻有效样本的 `Δtotal_commands_processed / Δ秒`，单位次/秒，包含实例自身收到的监控命令 |
| 近 5 分钟实例命中率 | `Δkeyspace_hits / (Δkeyspace_hits + Δkeyspace_misses)`。分母为 0 显示“— 暂无访问”，不表示业务层命中率 |
| 客户端连接、过期键、淘汰键 | `connected_clients` 取当前值，`expired_keys` 与 `evicted_keys` 取最近 5 分钟增量 |

### MongoDB

[内置服务初始化](../../app/storage/ready.py#L59) 为业务账号授予指定库的 `readWrite`。首版无需 `serverStatus` 或管理员凭据。外部部署遵循相同的业务库范围。

| 指标 | 取值与边界 |
| --- | --- |
| 应用读写速率 | 在 `StorageClients` 的业务客户端注册命令监听。按当前库统计成功读命令（find、getMore、count、distinct、只读 aggregate 等）及写命令（insert、update、delete、findAndModify 等），除以时间桶的实际秒数。批量写按命令计，排除心跳、ping、dbStats 和无法分类的聚合管道。仅在回调中累加计数和耗时，不存命令正文与响应。[PyMongo 监听接口](https://www.mongodb.com/docs/languages/python/pymongo-driver/current/monitoring-and-logging/monitoring/) |
| 命令耗时 P95 | 对每个桶内成功的上述读写命令合并统计耗时直方图，显示第 95 百分位（ms），无样本为“—”。时间聚合先合并分布，再取分位数 |
| 存储分布 | 每 5 分钟对业务库单独获取一次 `dbStats`。同[数据库管理](../../app/db/maintenance.py#L232)复用字段。物理占用 `totalSize = storageSize + indexSize`，逻辑数据量 `dataSize` 单列。无法读取时保留命令趋势。[MongoDB dbStats](https://www.mongodb.com/docs/manual/reference/command/dbstats/) |

数据库管理原有的精确统计、备份和恢复均维持原入口与执行方式。性能轮询不调用整套维护查询，不启动精确计数任务。

## 采样窗口与接口草案

- 内存环形缓冲区保留最近 6 小时、每服务最多 1,441 个时间点。重启或目标切换后重新积累，首个采样点不计算差值。实例变更、计数器回退、采样间断均重新建立基线，不补零或连线。五分钟指标不足一窗时提示“采集中”。
- 支持 15 分钟、1 小时、6 小时，默认 1 小时。分别按 15 秒、1 分钟、5 分钟返回，速率按有效时长加权，内存取桶末有效值。末桶标注实际截止时间。连接读数与内存、空间快照分别标注采样时间，避免把页面刷新时间当作内存采样时间。鼠标悬停、触控点按和键盘方向键显示时间、读数和单位。
- 管理员使用现有 [POST /do](../../web/main.py#L166)，通过 [WebAction](../../web/action.py#L89) 的缓存或数据库管理权限及同源校验。参数只接受已知服务与时间范围，不能指定任意地址、键或数据库命令。
- 新增 `get_storage_metrics`，请求 `{"service":"valkey","window":"1h"}`，服务可选 `valkey` 或 `mongodb`。返回 `code, service, mode, connection, sampled_at, interval_seconds, latest, series, unavailable, alert_id`。每条序列包含时间戳和可空数值，时间统一为 UTC，内存和空间以字节返回，由前端显示为 KiB、MiB、GiB。缺值原因逐字段返回。连接正常时 `alert_id` 为空。
- 扩展 `get_system_cache_info`，保留原 `backend, caches[]`、有效期与热刷新信息。新增 `snapshot_state`（loading、ready、partial、stale、unavailable）、`known_memory_bytes`、`missing_count`、`stats_at`。沿用该接口原有的 Unix 秒时间戳。行级示例如下。

```json
{
  "name": "recognition_detail",
  "label": "TMDB 作品详情",
  "entries": 2460,
  "memory_bytes": 50541363,
  "stats_estimated": true,
  "sample_count": 128,
  "memory_reason": null,
  "ttl_seconds": 604800
}
```

## 验收要点

1. 使用测试前缀分别写入普通键、V3 条目和辅助键，混入其他应用及旧世代键。小样本对照逐键结果，大样本验证上限、去重与分组总和，清理后回到 0 B。
2. 拒绝单项统计权限、让采样键过期或中断扫描。核对未知、已统计小计、全空及过期四种表现，不能把部分结果当作全部。多页同时打开只运行一轮扫描。
3. 单独停用每种服务，验证延迟和趋势断点、断连跳转和恢复。外部共享缓存无实例级查询，数据库统计受限不影响读写速率。
4. 模拟无请求、重启、计数回退和连接切换。检查无负速率、虚假命中率或跨实例连线。切到性能页及返回时维持原有有效期编辑保护和备份进度。
