# NAS-Tools

NAS-Tools 管理影视订阅、下载和媒体库整理。前端使用 Vue 和 Quasar，v4 后端使用 FastAPI，业务数据存储在 MongoDB，缓存使用 Valkey。

- [Docker 镜像](https://hub.docker.com/r/coolkid903/nas-tools)
- [发行版本](https://github.com/Coolkids/nas-tools/releases)
- [前端仓库](https://github.com/Coolkids/nas-tools-web) · [许可证](LICENSE.md)
- [部署说明](docker/readme.md) · [硬件要求](docs/hardware-requirements.md) · [数据库迁移、备份和回退](docs/database-storage.md)

## 版本对应与 v3 归档

| NAS-Tools | 后端 | 前端 | 存储 | Docker 标签 |
| --- | --- | --- | --- | --- |
| v4.0.0 起 | FastAPI | NAS-Tools Web v4.x | MongoDB 与 Valkey | `v4`、`v4.0.0`（也提供 `4.0.0`） |
| v3.x 归档 | Flask | NAS-Tools Web v2.x | 各版本原有的 SQLite、MySQL、MariaDB 或 PostgreSQL 配置 | `v3`，或固定到已发布的数字标签，如 `3.3.10` |

v3 源码和说明保留在 [后端 v3 分支](https://github.com/Coolkids/nas-tools/tree/v3) 与 [前端 v2 分支](https://github.com/Coolkids/nas-tools-web/tree/v2)。可从 [v3.3.10 发布页](https://github.com/Coolkids/nas-tools/releases/tag/v3.3.10) 查看固定版本。v4 发布后，`latest` 跟随 v4。需要继续运行 v3 的部署应显式选择 `v3` 或具体版本。

Docker 镜像内已有匹配的前端。单独部署前端时，优先使用后端 Release 的 `nastools-release.json` 所记录的前端提交。不要将 v2 前端和 v4 后端混用。

## 主要功能

- 通过 Jackett 或 Prowlarr 检索资源，支持 RSS、影视订阅和自动下载。
- 支持 qBittorrent、Transmission、Aria2 及部分网盘下载器。
- 监听下载任务和目录变化，整理、命名并刮削媒体。支持硬链接、软链接、复制、移动，以及 rclone 和 RustFS 后端。
- 可对接 Emby、Jellyfin、Plex，以及企业微信、Telegram、Slack、Synology Chat、Gotify 等消息渠道。
- 提供 MCP 接口，按令牌权限查询媒体、管理订阅和预览整理计划。

## 安装与升级

> [!IMPORTANT]
> v4 默认内置 MongoDB 9.0.9：x86_64 必须支持 **AVX** 并满足 MongoDB 微架构要求，ARM64 必须达到 **ARMv8.2-A**。旧 CPU 或未透传指令集的虚拟机可能无法启动，即使能够运行 Docker。日常内置数据库部署建议 4 核、8 GiB 内存、SSD。安装或升级前请先查看 [部署硬件要求和检查方法](docs/hardware-requirements.md)。

### Docker

v4 首次发布后可使用固定镜像标签安装。将 [Compose 示例](docker/compose.yml) 复制到部署目录，根据宿主机修改媒体目录和运行用户。升级已有部署时，在原 Compose 文件中更新镜像标签，沿用原有挂载。以下命令在部署目录执行。

```sh
docker compose pull
docker compose up -d
```

默认从 `http://localhost:3010` 访问。首次登录使用配置模板中的账号，登录后请修改初始口令。持久挂载整个 `/config`。内置 MongoDB Community 9.0.9 使用 `/config/db/mongodb`，内置 Valkey 使用 `/config/cache/valkey`。两个服务也可分别使用外部实例。

**从 v3 升级前**，停止旧实例及所有数据库写入者，备份配置卷、数据库和密钥，并先用副本演练。新版容器首次启动会校验并迁移旧数据，缺少 MongoDB 或 Valkey 配置时使用相应的内置服务。目标 MongoDB 必须为空。迁移结束前不会启动业务。回退时使用旧镜像、原配置和原数据库，升级后新增的数据需要另行核对。[迁移与回退步骤](docs/database-storage.md)

### 本地运行

需要 uv、Python 3.14 或以上、支持事务的 MongoDB 副本集或分片集群，以及 Valkey。Docker 和 CI 使用 Python 3.15。本地按 [配置模板](config/config.example.yaml) 配置外部连接，v3 本地安装请先执行离线迁移。

```sh
git clone --recurse-submodules https://github.com/Coolkids/nas-tools.git
cd nas-tools
uv sync --locked --no-dev
export NASTOOL_CONFIG="$PWD/config/config.yaml"
test -f "$NASTOOL_CONFIG" || cp config/config.example.yaml "$NASTOOL_CONFIG"
# 先在 config.yaml 中设置 mongodb.mode 和 valkey.mode 为 external，并填写连接参数。
uv run --locked --no-dev python run.py
```

后端默认监听 3000。需要网页时，按 [前端 README](https://github.com/Coolkids/nas-tools-web#readme) 启动开发代理或部署构建产物。

## 常用设置

- 在设置页配置 TMDB、媒体库、索引器、下载器和通知渠道。现有部署升级时沿用容器内路径。
- 硬链接要求下载目录和媒体库在同一文件系统。容器中建议将共同父目录挂载到 `/data`，并为容器运行用户授权。
- 管理员可在数据库和缓存管理页修改连接。MongoDB 换库会停写迁移并校验数据。Valkey 更换连接后按需重建缓存。
- 大批量整理前先核对目录映射和转移模式。移动模式会删除源路径，启用监控前可用少量文件验证。
- 目录同步选择「移动」时，转移成功后会清理空源目录或只剩已知目录元数据、剧集 NFO 的源目录。监控根目录、仍有媒体或其他文件的目录会保留。

## 内置 MCP 服务（Codex）

NAS-Tools 提供 Streamable HTTP 接口，可查询媒体和订阅、添加订阅、预览文件整理，并按令牌权限执行整理。Docker 版的网页、管理 API 和 MCP 共用 **3010** 端口，无需额外启动服务或映射 3001。部署与反向代理示例见 [Docker 部署说明](docker/readme.md#mcp-访问与反向代理)。

### 启用与连接

1. 使用管理员账号从客户端将要访问的站点登录。浏览器和 NAS-Tools 在同一台机器上时，可用 `http://localhost:3010`。从其他机器访问请使用 HTTPS，例如 `https://nas.example.com`。通过局域网 IP 直接访问的 HTTP 地址无法管理 MCP。
2. 打开 **设置 → MCP 管理**，点击 **启用服务**。启用时会绑定当前站点的协议、主机名和端口。切换域名、端口或协议后，请在新地址停用并重新启用服务，再更新客户端地址。
3. 在 **访问令牌** 中为每个客户端单独创建令牌，选择权限和有效期（1 至 365 天或长期有效）。首次连接建议只选 `status:read` 和 `subscriptions:read`。立即保存生成的令牌，页面关闭后无法再次查看明文。
4. 点击 **复制 Codex 配置**，将内容写入 `~/.codex/config.toml`。已有同名配置时替换该段。将占位符换成专用令牌，保留 `Bearer` 后面的空格，切勿将真实令牌提交到仓库。

```toml
[mcp_servers.nas_tools]
url = "https://nas.example.com/mcp"
http_headers = { Authorization = "Bearer <替换为专用Token>" }
```

重新加载客户端的 MCP 连接，向 Codex 发送「调用 nas_tools 的 service_status，显示服务状态、当前权限和可用工具」。管理页的 **调用记录** 可用于确认请求是否到达。连接地址必须以 `/mcp` 结尾，不能加尾斜杠或查询参数。

### 权限与使用示例

| 权限 | 可执行操作 | 依赖权限 |
| --- | --- | --- |
| `status:read` | 查看服务状态及当前令牌权限 | 无 |
| `subscriptions:read` | 查询 TMDB、索引器和长期未更新订阅，预览搜索词 | 无 |
| `subscriptions:add` | 提交已确认的订阅，可能触发自动下载 | `subscriptions:read` |
| `organize:preview` | 扫描已授权的来源目录，核对作品、季集与目标路径 | 无 |
| `organize:write` | 创建并直接执行整理批次 | `organize:preview` |
| `organize:attachments` | 查看同名附件，执行附件操作 | `organize:write` |

- **检查订阅**：「检查超过 30 天未更新的电视剧订阅，区分待播、观测期不足和长期无进展。」首次启用时观测历史可能不足，缺集不一定意味着长期停更。
- **添加订阅**：「预览《碧蓝之海》第二季，列出所有索引器，等我确认后再添加。」必须明确选择至少一个索引器。按排除方式选择时，最终保存的是当时选中的索引器，新索引器不会自动加入。
- **整理入库**：创建令牌时勾选整理权限，逐行填写程序可访问的来源目录绝对路径，例如 `/data/downloads`。可在令牌列表中追加或取消目录授权。预览需要读取权限，执行整理还需要写入权限。目标媒体库沿用系统配置。
- **执行批次**：已有和新建的写入令牌都可以直接启动新批次。客户端核对清单后，使用 `organize_execute(start=true)` 启动批次。附件操作还需要附件权限。可在 **整理批次** 中查看进度、暂停或取消。暂停后需在网页允许继续。升级前待批准的批次仍需确认。

点击 **编辑令牌** 可增减权限、修改有效期或续期，密钥不变。默认保留原到期时间，修改天数后从保存时起算。已撤销的令牌无法恢复。轮换令牌后，旧令牌立即失效，需更新客户端配置。新令牌保留原有效期和来源目录授权。

### 连接排查

| 现象 | 检查方法 |
| --- | --- |
| 401 | 检查专用令牌是否过期、已撤销或已轮换，确认代理保留了 Authorization 请求头。 |
| 403 | 对照管理页的授权地址，检查协议、域名、端口及代理转发头。 |
| 404 或返回网页 | 确认已启用服务、使用精确路径 `/mcp`，且代理指向容器的 3010 端口。 |
| 502 或服务未运行 | 检查容器日志中是否有「内置 MCP 启动失败」，确认已更新完整镜像。 |
| 缺少工具或提示无权限 | 查看当前令牌的授权范围，更新配置后重新连接客户端。 |
| 整理目录为空 | 确认授权给了当前令牌，并且填写的是 NAS-Tools 运行时可访问的绝对路径。 |

## AI 推理与 anitopy-ml

[anitopy-ml](https://github.com/Coolkids/anitopy-ml) 是一个本地运行的多语言媒体标题解析项目，使用 XLM-R 模型从中日英混合的文件名中抽取作品名、别名、季数、集数、发布组、片源、编码和字幕等字段。NAS-Tools 通过 HTTP 调用它的解析接口，将结果与本地规则解析共同用于媒体名称识别。后续作品信息匹配仍由 TMDB 等媒体信息源完成。

anitopy-ml 需要单独部署，模型权重不包含在 NAS-Tools 中。可按 [anitopy-ml Docker 部署说明](https://github.com/Coolkids/anitopy-ml/blob/main/docs/Docker%E5%AE%B9%E5%99%A8%E9%83%A8%E7%BD%B2.md)启动推理服务，并确认 NAS-Tools 所在主机或容器能够访问该服务。

在 `config/config.yaml` 中配置 `recognition.providers.anitopy_ml`：

```yaml
recognition:
  providers:
    anitopy_ml:
      enabled: true
      endpoint: "http://anitopy-ml:8000"
      model_revision: "v11"
```

`enabled` 用于启用或关闭 anitopy-ml 解析器。`endpoint` 填服务的基础地址，NAS-Tools 会在请求时调用其 `/v1/parse` 接口。更换模型版本时更新 `model_revision`，避免继续使用旧模型对应的解析缓存。也可以在 WEB 设置中调整 AI 推理开关和接口地址，设置页面会同步新旧配置字段。直接编辑 YAML 时以上 `recognition.providers.anitopy_ml` 配置为准。

如果 NAS-Tools 与 anitopy-ml 分别运行在 Docker 容器中，`endpoint` 应填写两者所在 Docker 网络可访问的服务名和端口（例如 `http://anitopy-ml:8000`）。容器内的 `localhost` 指向 NAS-Tools 自身。服务部署在另一台机器时，填写 NAS-Tools 可以访问的主机地址和映射端口。关闭解析器或服务暂时不可用时，本地规则解析仍可继续工作。

## 发布

后端发布使用 Actions 中的 **构建与发布 NAS-Tools**。默认只构建 amd64 和 arm64 镜像。前后端版本号一致且构建通过后，才在后端 `main` 上选择发布。工作流将前端解析为固定提交，发布时生成镜像摘要和迁移工具附件，v4 工作流不更新 `v3` 镜像标签。

详见 [发行前检查](docs/release.md)。
