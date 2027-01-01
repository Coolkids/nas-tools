![logo-blue](https://user-images.githubusercontent.com/51039935/197520391-f35db354-6071-4c12-86ea-fc450f04bc85.png)
# NAS媒体库资源归集、整理自动化工具

[![GitHub stars](https://img.shields.io/github/stars/Coolkids/nas-tools?style=plastic)](https://github.com/Coolkids/nas-tools/stargazers)
[![GitHub forks](https://img.shields.io/github/forks/Coolkids/nas-tools?style=plastic)](https://github.com/Coolkids/nas-tools/network/members)
[![GitHub license](https://img.shields.io/github/license/Coolkids/nas-tools?style=plastic)](https://github.com/Coolkids/nas-tools/blob/master/LICENSE.md)

> 前端界面已独立拆分至 [nas-tools-web](https://github.com/Coolkids/nas-tools-web)

> [FastAPI、MongoDB 与 Valkey 改造方案](ARCHITECTURE_MIGRATION.md) · [旧库迁移、备份与回退](docs/database-storage.md)


Docker：https://hub.docker.com/r/coolkid903/nas-tools


## 功能：

本软件的初衷是实现影视资源的自动化管理，释放双手、聚焦观影。资源检索和订阅面向公开 BT 资源。

### 1、资源检索和订阅
* 站点RSS聚合，想看的加入订阅，资源自动实时追新。
* 通过微信、Telegram、Slack、Synology Chat或者WEB界面聚合资源搜索下载，最新热门资源一键搜索或者订阅。
* 与豆瓣联动，在豆瓣中标记想看后台自动检索下载，未出全的自动加入订阅。

### 2、媒体库整理
* 监控下载软件，下载完成后自动识别真实名称，硬链接到媒体库并重命名。
* 对目录进行监控，文件变化时自动识别媒体信息硬链接到媒体库并重命名。
* 解决保种与媒体库整理冲突的问题，专为中文环境优化，支持国产剧集和动漫，重命名准确率高，改名后Emby/Jellyfin/Plex完美刮削海报墙。
* 可调用 [anitopy-ml](https://github.com/Coolkids/anitopy-ml) AI推理服务解析影视发布标题，提取作品名、季集数、发布组和音视频规格等结构化信息。

### 3、消息服务
* 支持微信、Telegram、Slack、Synology Chat、Bark、PushPlus、爱语飞飞等近十种渠道图文消息通知
* 支持通过微信、Telegram、Slack、Synology Chat远程控制订阅和下载。
* Emby/Jellyfin/Plex播放状态通知。


## 安装
### 1、Docker
```
docker pull coolkid903/nas-tools:latest
```
参阅 [Docker 部署说明](docker/readme.md) 和 [MCP 配置说明](#内置-mcp-服务codex)。

### 2、本地运行
推荐使用 uv 管理虚拟环境和项目依赖（需要 Python 3.14 或更高版本）：
```
git clone -b main https://github.com/Coolkids/nas-tools.git --recurse-submodules
cd nas-tools
uv sync --locked --no-dev
export NASTOOL_CONFIG="/xxx/config/config.yaml"
mkdir -p "$(dirname "$NASTOOL_CONFIG")"
cp -n config/config.example.yaml "$NASTOOL_CONFIG"
# 新安装请先编辑配置，把 mongodb 和 valkey 的 mode 设为 external，填写连接参数。
# 旧安装需先按迁移说明完成离线切换。
uv run --locked --no-dev python -m app.storage.ready && uv run --locked --no-dev python run.py
```

本地运行需自行提供支持事务的 MongoDB 副本集或分片集群，以及 Valkey 服务。只有 Docker 入口负责启动内置服务。

仓库只提供 [默认配置模板](config/config.example.yaml)。启动时若 `NASTOOL_CONFIG` 指向的文件不存在，程序会复制模板生成配置。已有文件会保留。请将密码和 API 密钥写入本地 `config.yaml`，不要写入模板。

本分支使用 MongoDB 和 Valkey，均可独立选择内置或外部服务。内置 MongoDB 数据保存在配置目录的 `db/mongodb`，需持久挂载整个配置目录。旧版先停写并使用独立导出工具迁移，具体步骤见[数据库与存储维护说明](docs/database-storage.md)。

## 配置
### 1、申请相关API KEY
* 申请TMDB用户，在 https://www.themoviedb.org/ 申请用户，得到API KEY。

* 申请消息通知服务
  1) 微信（推荐）：在 https://work.weixin.qq.com/ 申请企业微信自建应用，获得企业ID、自建应用secret、agentid， 微信扫描自建应用二维码可实现在微信中使用消息服务，无需打开企业微信
  2) Telegram（推荐）：关注BotFather申请机器人获取token，关注getuserID拿到chat_id。该渠道支持远程控制，详情参考："5、配置微信/Telegram/Slack远程控制"。
  3) Slack：在 https://api.slack.com/apps 申请应用，该渠道支持远程控制，详情参考频道说明。
  4) Synology Chat：在群晖中安装Synology Chat套件，点击Chat界面"右上角头像->整合->机器人"创建机器人，"传出URL"设置为："NAStool地址/synology"，"传入URL"及"令牌"填入到NAStool消息服务设置中，该渠道支持远程控制。
  5) 其它：仍然会持续增加对通知渠道的支持，API KEY获取方式类似，不一一说明。

### 2、基础配置
* 文件转移模式说明：目前支持六种模式：复制、硬链接、软链接、移动、RCLONE、RustFS。

  1) 复制模式下载做种和媒体库是两份，多占用存储（下载盘大小决定能保多少种），好处是媒体库的盘不用24小时运行可以休眠；

  2) 硬链接模式不用额外增加存储空间，一份文件两份目录，但需要下载目录和媒体库目录在一个磁盘分区或者存储空间；软链接模式就是快捷方式，需要容器内路径与真实路径一致才能正常使用；

  3) 移动模式会移动和删除原文件及目录；
  
  4) RCLONE模式只针对RCLONE网盘使用场景，**注意，使用RCLONE模式需要自行映射rclone配置目录到容器中**，具体参考设置项小问号说明； 
  
  5) RustFS只针对S3/云原生场景，**注意，使用RustFS，媒体库应当设置为/bucket名/类别名**，例如,bucket的名字叫cloud,电影的分类文件夹名叫movie，则媒体库电影路径为：/cloud/movie,最好母集用s3fs挂载到/cloud/movie，只读就行。使用前请以运行NASTool的用户配置`NASTOOL`别名，例如：`rc alias set NASTOOL http://RustFS地址:9000 access_key secret_key`。


* 启动程序并配置：Docker 默认通过 3010 端口访问，默认用户密码：admin/password（docker需要参考教程提前映射好端口、下载目录、媒体库目录）。登录管理界面后，在设置中根据每个配置项的提示在WEB页面修改好配置（基础设置中有标红星的是必须要配置的，如TMDB APIKEY等），每一个配置项后都有小问号，点击会有详细的配置说明，推荐阅读。需要重启生效的配置，请通过运行进程或容器管理工具重启。

### 内置 MCP 服务（Codex）

NAS-Tools 提供 Streamable HTTP 接口，可查询媒体和订阅、添加订阅、预览文件整理，并按令牌权限执行整理。Docker 版的网页、管理 API 和 MCP 共用 **3010** 端口，无需额外启动服务或映射 3001。部署与反向代理示例见 [Docker 部署说明](docker/readme.md#mcp-访问与反向代理)。

#### 启用与连接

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

#### 权限与使用示例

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

#### 连接排查

| 现象 | 检查方法 |
| --- | --- |
| 401 | 检查专用令牌是否过期、已撤销或已轮换，确认代理保留了 Authorization 请求头。 |
| 403 | 对照管理页的授权地址，检查协议、域名、端口及代理转发头。 |
| 404 或返回网页 | 确认已启用服务、使用精确路径 `/mcp`，且代理指向容器的 3010 端口。 |
| 502 或服务未运行 | 检查容器日志中是否有「内置 MCP 启动失败」，确认已更新完整镜像。 |
| 缺少工具或提示无权限 | 查看当前令牌的授权范围，更新配置后重新连接客户端。 |
| 整理目录为空 | 确认授权给了当前令牌，并且填写的是NAS-Tools 运行时可访问的绝对路径。 |

### AI 推理与 anitopy-ml

[anitopy-ml](https://github.com/Coolkids/anitopy-ml) 是一个本地运行的多语言媒体标题解析项目，使用 XLM-R 模型从中日英混合的文件名中抽取作品名、别名、季数、集数、发布组、片源、编码和字幕等字段。NAS-Tools 通过 HTTP 调用它的解析接口，将结果与本地规则解析共同用于媒体名称识别；后续作品信息匹配仍由 TMDB 等媒体信息源完成。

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

`enabled` 用于启用或关闭 anitopy-ml 解析器；`endpoint` 填服务的基础地址，NAS-Tools 会在请求时调用其 `/v1/parse` 接口；更换模型版本时更新 `model_revision`，避免继续使用旧模型对应的解析缓存。也可以在 WEB 设置中调整 AI 推理开关和接口地址，设置页面会同步新旧配置字段。直接编辑 YAML 时以上 `recognition.providers.anitopy_ml` 配置为准。

如果 NAS-Tools 与 anitopy-ml 分别运行在 Docker 容器中，`endpoint` 应填写两者所在 Docker 网络可访问的服务名和端口（例如 `http://anitopy-ml:8000`）；容器内的 `localhost` 指向 NAS-Tools 自身。服务部署在另一台机器时，填写 NAS-Tools 可以访问的主机地址和映射端口。关闭解析器或服务暂时不可用时，本地规则解析仍可继续工作。

### 3、设置媒体库服务器
支持 Emby、Jellyfin、Plex，设置媒体服务器后可以对本地资源进行判重避免重复下载，同时能标识本地已存在的资源：
* 在Emby/Jellyfin/Plex的Webhook插件中，设置地址为：http(s)://IP:PORT/emby、jellyfin、plex，用于接收播放通知（可选）
* 将Emby/Jellyfin/Plex的相关信息配置到”设置-》媒体服务器“中
* 如果启用了默认分类，需按如下的目录结构分别设置好媒体库；如是自定义分类，请按自己的定义建立好媒体库目录，分类定义请参考default-category.yaml分类配置文件模板。注意，开启二级分类时，媒体库需要将目录设置到二级分类子目录中（可添加多个子目录到一个媒体库，也可以一个子目录设置一个媒体库），否则媒体库管理软件可能无法正常搜刮识别。
   > 电影
   >> 精选
   >> 华语电影
   >> 外语电影
   >> 动画电影
   > 
   > 电视剧
   >> 国产剧
   >> 欧美剧
   >> 日韩剧
   >> 动漫
   >> 纪录片
   >> 综艺
   >> 儿童

### 4、配置下载器及下载目录
支持qbittorrent（推荐）、transmission、aria2、115网盘、pikpak网盘等，右上角按钮设置好下载目录。

### 5、配置同步目录
* 目录同步可以对多个分散的文件夹进行监控，文件夹中有新增媒体文件时会自动进行识别重命名，并按配置的转移方式转移到媒体库目录或指定的目录中。
* 如将下载软件的下载目录也纳入目录同步范围的，建议关闭下载软件监控功能，否则会触发重复处理。

### 5、配置微信/Telegram/Slack/Synology Chat远程控制
配置好微信、Telegram、Slack或Synology Chat机器人后，可以直接通过移动端发送名字实现自动检索下载，以及通过菜单控制程序运行。

1) **微信消息推送及回调**

  * 配置消息推送代理

  由于微信官方限制，2022年6月20日后创建的企业微信应用需要有固定的公网IP地址并加入IP白名单后才能接收到消息，使用有固定公网IP的代理服务器转发可解决该问题

    如使用 Nginx 搭建代理服务，需在配置中增加以下代理配置：
    ```
    location /cgi-bin/gettoken {
      proxy_pass https://qyapi.weixin.qq.com;
    }
    location /cgi-bin/message/send {
      proxy_pass https://qyapi.weixin.qq.com; 
    }
    ```

    如使用 Caddy 搭建代理服务，需在配置中增加以下代理配置（`{upstream_hostport}` 部分不是变量，不要改，原封不动复制粘贴过去即可）。
    ```
    reverse_proxy https://qyapi.weixin.qq.com {
      header_up Host {upstream_hostport}
    }
    ```

    如使用 Traefik 搭建代理服务，需在额外配置:
    ```
    loadBalancer.passHostHeader=false
    ```

    注意：代理服务器仅适用于在微信中接收工具推送的消息，消息回调与代理服务器无关。


  * 配置微信消息接收服务
  在企业微信自建应用管理页面-》API接收消息 开启消息接收服务：
 
    1) 在微信页面生成Token和EncodingAESKey，并在NASTool设置->消息通知->微信中填入对应的输入项并保存。

    2) **重启NASTool**。

    3) 微信页面地址URL填写：http(s)://IP:PORT/wechat，点确定进行认证。


  * 配置微信菜单控制
  通过菜单远程控制工具运行，在https://work.weixin.qq.com/wework_admin/frame#apps 应用自定义菜单页面按如下图所示维护好菜单，菜单内容为发送消息，消息内容随意。

   **一级菜单及一级菜单下的前几个子菜单顺序需要一模一样**，在符合截图的示例项后可以自己增加别的二级菜单项。

   ![image](https://user-images.githubusercontent.com/54088512/218261870-ed15b6b6-895f-45e4-913c-4dda75144a9a.png)


2) **Telegram Bot机器人**

  * 在NASTool设置中设置好本程序的外网访问地址，根据实际网络情况决定是否打开Telegram Webhook开关。

  **注意：WebHook受Telegram限制，程序运行端口需要设置为以下端口之一：443, 80, 88, 8443，且需要有以网认证的Https证书；非WebHook模式时，不能使用NAStool内建的SSL证书功能。**

  * 在Telegram BotFather机器人中按下表维护好bot命令菜单（要选），选择菜单或输入命令运行对应服务，输入其它内容则启动聚合检索。

3) **Slack**

  * 详情参考频道说明

  **命令与功能对应关系**

   |  命令   | 功能      |
   |---------| ----  |
   | /rss  | RSS订阅   |
   | /ssa   | 订阅搜索    |
   | /ptt  | 下载文件转移  |
   | /ptr  | 自动删种    |
   | /udt | 系统更新    |
   | /tbl   | 清理转移缓存  |
   | /trh   | 清理RSS缓存 |
   | /rst  | 目录同步    |
   | /db   | 豆瓣想看    |
   | /utf   | 重新识别    |

4) **Synology Chat**

  * 无需额外设置，注意非同一服务器搭建的，还需要在基础设置->安全中调整IP地址限制策略。

### 6、配置索引器
在 Jackett 或 Prowlarr 中配置公开索引站，再到 **设置 → 索引器** 填写对应服务的地址和 API Key。搜索和订阅不设最低做种人数，仍可按做种数排序。

### 7、配置 RSS
订阅公开 RSS 时，建议选择影视资源分类并保留副标题，以便识别资源。

### 8、整理存量媒体资源
如果你的存量资源所在的目录与你目录同步中配置的源路径目的路径相同，则可以通过WEBUI或微信/Telegram的“目录同步”按钮触发全量同步。 

如果不相同则可以按以下说明操作，手工输入命令整理特定目录下的媒体资源：

说明：-d 参数为可选，如不输入则会自动区分电影/电视剧/动漫分别存储到对应的媒体库目录中；-d 参数有输入时则不管类型，都往-d目录中转移。

* Docker版本，宿主机上运行以下命令，nas-tools修改为你的docker名称，修改源目录和目的目录参数。
   ```
   docker exec -it nas-tools sh
   python3 /nas-tools/app/filetransfer.py -m link -s /from/path -d /to/path
   ```
* 本地直接运行的，cd 到程序根目录，执行以下命令，修改配置文件、源目录和目的目录参数。
   ```
   export NASTOOL_CONFIG=config/config.yaml
   python3 app/filetransfer.py -m link -s /from/path -d /to/path
   ```

## 鸣谢
* 感谢 PR 代码、完善WIKI、发布教程的所有大佬
