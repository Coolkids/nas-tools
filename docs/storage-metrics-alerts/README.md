# NAStool 存储性能与告警中心

**设计评审稿 · v4**　[桌面与移动端对照](review.html)　[离线交互原型](index.html)　[指标与内存统计设计](metrics.md)　[告警采集与恢复设计](alerts.md)　[系统异常与外部 HTTP 清单](failure-sources.md)

这次调整保留原有管理入口，在「设置 → 基础设置 → 缓存」和「数据库」里分别增加「性能指标」。顶栏的告警按钮紧挨实时日志。管理员可以从故障进入对应设置，也可以从断连的指标页返回告警详情。

打开本目录的 `review.html` 可以对照 17 个场景，切换桌面端或移动端并查看原图。选择「打开交互原型」进入该场景。两个 HTML 文件都可离线使用，无需运行 NAS-Tools。仓库网页端可直接查看下表中的 PNG。

| 场景 | 桌面端 | 移动端 | 评审重点 |
| --- | --- | --- | --- |
| Valkey 性能指标 | [桌面](screens/valkey-desktop.png) | [手机](screens/valkey-mobile.png) | 应用缓存与实例内存、命中率、延迟、吞吐趋势 |
| MongoDB 性能指标 | [桌面](screens/mongodb-desktop.png) | [手机](screens/mongodb-mobile.png) | 读写速率、连接延迟、命令耗时、物理占用 |
| 缓存管理 | [桌面](screens/cache-desktop.png) | [手机](screens/cache-mobile.png) | 合计、分组、单项内存与分布 |
| 告警中心 | [桌面](screens/alerts-desktop.png) | [手机](screens/alerts-mobile.png) | 顶栏入口、等级、来源、合并计数 |
| 图片资源下载 | [桌面](screens/artwork-desktop.png) | [手机](screens/artwork-mobile.png) | 季海报下载返回 503，保留同一目标补写条件 |
| 媒体信息刮削 | [桌面](screens/scrape-desktop.png) | [手机](screens/scrape-mobile.png) | 转移成功后 NFO 写入失败，区分本地权限和网络原因 |
| TMDB 请求失败 | [桌面](screens/tmdb-desktop.png) | [手机](screens/tmdb-mobile.png) | 剧集详情限流、建议等待时间与恢复条件 |
| 外部 HTTP | [桌面](screens/http-desktop.png) | [手机](screens/http-mobile.png) | 跨来源筛选，未收到响应时显示 TLS 失败阶段 |
| 系统内部异常 | [桌面](screens/system-desktop.png) | [手机](screens/system-mobile.png) | 目录同步任务中断、影响与人工核对 |
| 下载任务失败 | [列表与详情](screens/alerts-desktop.png) | [详情](screens/manual-mobile.png) | 影响、处理建议、任务入口 |
| 手动清除 | [桌面](screens/confirm-desktop.png) | [手机](screens/confirm-mobile.png) | 单条二次确认，保留原下载任务 |
| 搜索超时 | [桌面](screens/timeout-desktop.png) | [手机](screens/timeout-mobile.png) | 重复发生时间线与自动清除条件 |
| 历史记录 | [桌面](screens/history-desktop.png) | [手机](screens/history-mobile.png) | 区分自动恢复、手动清除 |
| MongoDB 恢复 | [列表与详情](screens/history-desktop.png) | [详情](screens/recovered-mobile.png) | 回看中断至恢复的全过程 |
| Valkey 断连 | [桌面](screens/offline-desktop.png) | [手机](screens/offline-mobile.png) | 过期时间、图表断点、定位告警 |
| MongoDB 统计受限 | [桌面](screens/limited-desktop.png) | [手机](screens/limited-mobile.png) | 保留可读指标，不误报连接中断 |
| 缓存部分缺值 | [桌面](screens/partial-desktop.png) | [手机](screens/partial-mobile.png) | 已统计小计、缺失原因、重新统计 |

两张桌面图同时展示列表和详情，手机把列表和详情分开，因此共 32 张 PNG。桌面设计宽 1440 px，手机设计宽 390 px。较长页面按内容展开，实际使用时在固定顶栏和底部导航之间滚动。

## 一次排查如何完成

1. **检查缓存。** 打开[缓存管理](index.html#cache)，可见应用缓存约 186.40 MiB。展开「媒体识别与 AI」，在 112.60 MiB 的分组中找到占用 48.20 MiB 的「TMDB 作品详情」。选择「性能指标」，对照同一份应用估算与 Valkey 实例的 238.60 MiB。后者还包括辅助结构和服务开销。
2. **判断故障范围。** 打开[告警中心](index.html#alerts)。示例包含 5 条错误、4 条警告。Prowlarr 同站点发生 4 次超时，只占 1 条。选择「警告」及「索引器」可定位这条记录。它需等该站点真实搜索成功才会自动移入历史。
3. **排查刮削和 HTTP。** 勾选[仅外部 HTTP](index.html#alerts/tls/http)，9 条中有 6 条涉及外部通信。叠加“TMDB”来源可以看到[详情请求限流](index.html#alerts/tmdb/http)。“图片资源”中的[季海报下载失败](index.html#alerts/art)可同时按 HTTP 查到，已下载后因权限不足而无法写入的图片只在业务来源中显示。取消 HTTP 筛选后可查[刮削写入](index.html#alerts/nfo)和[系统内部异常](index.html#alerts/worker)。
4. **核对一次性错误。** 取消所有筛选，选择[下载任务失败](index.html#alerts/job)，检查下载目录和任务状态后选择「清除告警」。取消时保留原记录，确认后角标从 9 变成 8。操作不会重新提交、取消或删除任务。
5. **验证恢复。** 打开[缓存断连示例](index.html#offline)，点「查看告警」定位 Valkey。原型右上角的账号按钮提供「模拟可自愈故障恢复」，可观察自动类转入历史、手动类留在活动列表。选择「重置示例」恢复初始数据。

原型使用固定示例数据，无后端连接。刷新按钮仅演示快照更新，模拟恢复由评审者触发。顶栏账号内的场景切换仅供评审。真实日志、下载器、备份、连接编辑、有效期和清理等原有操作未接入，点击不会修改系统。

## 页面与导航

| 落点 | 拟用路由 | 进入与退出 |
| --- | --- | --- |
| 缓存管理 / 性能指标 | `/basic?tab=cache` / `/basic?tab=cache&view=metrics` | 默认管理，保留连接设置、类型筛选、有效期、清理及识别缓存策略 |
| 数据库管理 / 性能指标 | `/basic?tab=database` / `/basic?tab=database&view=metrics` | 默认管理，保留精确统计、迁移报告、备份与恢复。已有 `task` 持续跟踪 |
| 告警中心 | `/alerts` / `/alerts?view=history` | 通过顶栏进入。级别、来源、仅外部 HTTP 和选中记录映射至 `level`、`source`、`external_http`、`id`，返回原页面时恢复筛选和滚动位置 |

同一设置组内切换视图只改 `view`，保留管理组件的输入和进行中任务。未保存表单、有效期弹窗和恢复确认沿用现有离开保护。退出分组时清理只属于该组的参数。从其他页面点击告警也要经过原路由的离开保护。告警详情提供对应的应用内入口和关联日志。日志已轮转时说明记录已过期，仍保留脱敏摘要。

**桌面端**沿用现有 64 px 顶栏、240 px 导航和基础设置分组。指标按四列展示，主图下方放趋势与明细。告警列表和详情并排，默认选中首条。筛选只影响列表，角标始终统计全部活动告警。

**移动端**沿用 56 px 顶栏与底栏。原有日志按钮在小屏隐藏，方案将其与新增三角告警按钮一起常驻顶部，保留消息铃铛，主题切换收进账号菜单。设置分组在紧凑布局下收为返回入口。指标改两列，图表和明细纵向排列。告警详情独立一屏，返回列表时保留筛选。桌面和手机都用图标加文字表达级别和处理状态。

## 状态与行为约定

- **刷新**　默认显示最近 1 小时，可切换 15 分钟和 6 小时。指标与顶栏摘要每 15 秒获取一次，打开告警中心时以列表响应同步摘要，避免重复请求。页面隐藏时暂停前端轮询，恢复可见立即拉取一次。重试采用退避，旧请求不得覆盖新筛选。后端的故障探测不依赖页面打开。
- **角标**　存在错误时用红色，只有警告时用琥珀色。零条隐藏，超过 99 显示 `99+`。查看不减数。获取失败保留上次结果，标注“状态未更新”，首次获取失败显示未知。没有活动告警和筛选无结果分别提示，后者提供重置筛选。
- **覆盖范围**　外部请求按业务来源展示，通用请求、直连的 SDK 和后台子进程都需要采集。重试、业务错误和日志共享一次故障的标识。未设置专用规则的内部异常归入“系统内部”。详见[错误清单与判定规则](failure-sources.md)。
- **恢复与清除**　搜索、连接故障须有同一对象的成功证据。超时过去、重启或一段时间无日志都不能证明恢复。无法判断已恢复的任务错误由管理员核对后清除。退出活动列表的记录可在历史回看。默认保留 30 天，最多 1,000 条。相关策略是本稿建议值。
- **权限与可用性**　首版按现有存储管理权限，仅管理员可见。告警状态独立于 MongoDB、Valkey。运行期间断连仍可查告警，启动阶段 Web 尚未就绪时需查启动日志。告警状态暂存于内存时显示持久化提示。采集、恢复和权限边界详见[技术设计](alerts.md)。
- **可访问性**　图表支持方向键、悬停和点按，数字保留单位。告警按钮提供含数量的可访问名称。弹窗支持 Esc 和焦点回到触发按钮，清除成功用状态提示播报。窄屏优先确保操作可见，长对象名允许换行。

## 实施顺序与验收

| 顺序 | 后端与前端改动范围 | 通过条件 |
| --- | --- | --- |
| 1 · 内存统计 | [缓存存储](../../app/utils/cache_backend.py)、[管理聚合](../../app/utils/system_cache.py)、`CacheManagement.vue` 与 `api/cache.ts` | 已知空、部分未知、无权限和完整估算可区分。分组与总量可复算，普通读取不会逐键查内存 |
| 2 · 性能页 | [运行时](../../app/runtime/lifecycle.py)、[存储客户端](../../app/storage/clients.py)、`BasicQuasarView.vue`、两套管理组件和共享图表 | 无需提升内置数据库权限。两页的计量范围、单位、时间与缺测状态明确，原有编辑与备份流程不回退 |
| 3 · 告警 | [业务事件接入](alerts.md)、[命令分发](../../web/action.py)、`AppHeader.vue`、`api/auth.ts` 与告警路由 | 按对象去重、连续成功恢复、单条手动清除及冲突校验有效。断开任一存储仍能查看相应活动告警 |
| 4 · 联调 | 前后端双仓，管理员与普通用户，内置和外部服务组合 | 核对手机 320 / 390 px、平板、桌面与深色主题，检查长名称、无数据、断网、过期、会话失效、双标签页并发和脱敏 |

依据为本仓库 `2824b0c` 与独立前端 `nas-tools-web` 的 v4.0.0 提交 `45db5a0`。前端路径均相对于该仓库的 `src/`。本目录只提供设计、静态图和离线原型，未实施业务逻辑或连接真实服务。
