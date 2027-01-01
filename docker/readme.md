## 特点

- 基于 Debian 13 slim，镜像体积小；
- 支持 amd64/arm64 架构；
- 内置 nginx + 独立前端（Vue 3），前后端分离；
- 网页、API 和内置 MCP 共用 3010 端口；
- 前端、后端及依赖随镜像发布，升级时拉取镜像并重建容器；
- 以非 root 用户执行任务，降低程序权限和潜在风险；
- 可以设置文件掩码权限 umask。

## 部署硬件要求

**先确认 CPU 指令集：** 内置 MongoDB 9.0.9 要求 x86_64 支持 AVX 且满足微架构要求，ARM64 至少 ARMv8.2-A。虚拟机需检查实际暴露的指令集。建议使用 4 核、8 GiB 内存和 SSD 运行内置数据库及缓存。小型部署和外部数据库方案、内核兼容性、启动前检查见[完整硬件要求](../docs/hardware-requirements.md)。

## 创建

宿主机先准备好可写的配置目录和媒体目录，按实际情况替换示例中的路径与 UID/GID。假设下载目录为 `/srv/media/downloads`、媒体库为 `/srv/media/library`，将 `/srv/media` 整体映射至 `/data`。在 NAS-Tools 中分别填写 `/data/downloads` 和 `/data/library`。已有部署请沿用原容器路径，避免使历史记录、目录授权和下载器路径失效。

持久挂载整个 `/config`。内置 MongoDB 数据位于 `db/mongodb`，内置 Valkey 数据位于 `cache/valkey`。旧版升级前先停止旧容器并备份配置卷和数据库。新版容器首次启动时会校验并迁移旧数据，配置缺少 MongoDB 或 Valkey 时启用相应的内置服务。手动迁移和回退见[数据库迁移和备份恢复](../docs/database-storage.md)。

首次启动时，若挂载目录中没有 `config.yaml`，NAS-Tools 会从镜像内的 `config/config.example.yaml` 创建 `/config/config.yaml`。常规重启保留已有配置。升级会备份原配置，保留业务设置和显式配置的外部服务。请勿将模板直接挂载为运行配置。

**docker cli**

```
docker run -d \
    --name nas-tools \
    --hostname nas-tools \
    -p 3010:3010 \
    -v "$(pwd)/config:/config" \
    -v /srv/media:/data \
    --user 1000:1000 \
    -e UMASK=000 \
    coolkid903/nas-tools:v4
```

**docker-compose**

```yaml
services:
  nas-tools:
    image: coolkid903/nas-tools:v4
    ports:
      - "3010:3010"
    user: "1000:1000"
    volumes:
      - ./config:/config
      - /srv/media:/data
    environment:
      - UMASK=000
    restart: always
    network_mode: bridge
    hostname: nas-tools
    container_name: nas-tools
```

## MCP 访问与反向代理

容器内 Nginx 监听 `3010`，将管理接口 `/api/v1/mcp-admin` 交给 FastAPI，将精确路径 `/mcp` 转发到 `127.0.0.1:3001`。MCP 随后端启动，管理员需在网页启用访问。保留 FastAPI 默认的 HTTP 端口 `3000`，不要单独映射 3000 或 3001。

- **本机使用**：将端口映射改为 `127.0.0.1:3010:3010`，从 `http://localhost:3010` 登录，对应的客户端地址为 `http://localhost:3010/mcp`。请统一使用同一主机名。
- **跨设备使用**：在 HTTPS 反向代理上使用独立域名，代理整个站点，保留外部 Host（含非默认端口）、请求路径和 Authorization，覆盖客户端传入的 X-Forwarded-Proto。限制后端端口仅对可信代理开放。若代理与 NAS-Tools 在同一宿主机上，可使用上面的回环端口映射。

下面是宿主机 Nginx 的示例，放在已配置证书、直接终止 TLS 的 `server` 块中。独立容器中的代理需将上游换为它可访问的 NAS-Tools 地址。

```nginx
location / {
    proxy_pass http://127.0.0.1:3010;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 300s;
}
```

从最终访问地址登录，按 [MCP 配置说明](../README.md#内置-mcp-服务codex) 创建令牌并连接。创建令牌时填写程序可访问的来源目录绝对路径，例如 `/data/downloads`。硬链接要求来源和目标在同一文件系统、同一挂载内，且容器用户具备相应权限。

## 后续如何更新

- 同一大版本可以使用 `docker compose pull && docker compose up -d --force-recreate` 更新。
- 从 v3 升级前按[迁移说明](../docs/database-storage.md)停写并备份。继续使用旧版本时固定到 `v3` 或具体 v3 数字标签。

## 自行构建

在后端仓库根目录运行以下命令。Dockerfile 从远端获取两个仓库的代码，默认使用各自的 `main`。本地未推送的提交和工作区源码不会被打包。构建已发布的版本时，请使用 Release 清单中的前后端提交。发布前检查见[发行说明](../docs/release.md)。

```sh
docker build -f docker/Dockerfile \
    --build-arg BACKEND_REF="$(git rev-parse HEAD)" \
    --build-arg FRONTEND_REF="$(git ls-remote --exit-code https://github.com/Coolkids/nas-tools-web.git refs/heads/main | cut -f1)" \
    -t nas-tools:local .
```

## 关于 user 的说明

- 如在使用诸如 emby、jellyfin、plex、qbittorrent、transmission、deluge、jackett、sonarr、radarr 等 docker 镜像，请保证创建本容器时的 UID/GID 和它们一样。
- 在 docker 宿主上，登陆媒体文件所有者的这个用户，然后分别输入 `id -u` 和 `id -g` 可获取到 uid和gid
- `1000:1000` 指运行的用户/用户组既UID/GID。

## 如果要硬连接如何映射

参考下图，由 imogel@telegram 制作。

![如何映射](volume.png)
