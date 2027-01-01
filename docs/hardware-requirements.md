# NAS-Tools v4 部署硬件要求

本文适用于 v4 的官方 Docker 镜像和本地部署。v4 使用 MongoDB 和 Valkey，与 v3 的 SQL 数据库部署要求不同。**能够运行 Docker、能够拉取 amd64/arm64 镜像，并不代表 CPU 支持镜像中所有程序的指令集。** 请在首次安装或从 v3 升级前检查以下条件。

## CPU 架构与指令集（必须先检查）

官方镜像仅发布 `linux/amd64` 和 `linux/arm64`。默认在容器内运行 MongoDB Community 9.0.9（来自 `mongo:9.0.9-resolute`）、Valkey、Python/FastAPI 和其他组件。其中内置 MongoDB 的 CPU 要求尤其重要。

| 架构 | 内置 MongoDB 的硬性要求 | 判定说明 |
| --- | --- | --- |
| amd64 / x86_64 | CPU 和运行环境必须提供 **AVX**，并满足 MongoDB 的最低微架构要求 | Intel Core 至少 Haswell 一代；Intel Celeron/Pentium 至少 Tiger Lake 一代；AMD 至少 Bulldozer 一代。实际型号可能缺少 AVX，必须核对。 |
| arm64 / aarch64 | **ARMv8.2-A 或更新**的微架构 | 仅支持 ARMv8-A、例如 Raspberry Pi 4（Cortex-A72）的设备不满足要求。ARM 不使用 x86 的 AVX 标志。 |
| i386、armv7 等 | 无官方镜像 | 不属于本项目当前发布目标。 |

以上是 [MongoDB 官方平台要求](https://www.mongodb.com/docs/manual/administration/production-notes/#platform-support-notes)，不是 NAS-Tools 自行设定的限制。AVX 和 AVX2 是不同指令集；不能仅凭 CPU 为 64 位、支持 SSE4.2 或产品名称判断兼容性。也不能把 AVX 检查通过当作所有微架构和第三方二进制均兼容的证明。

在 PVE/KVM、VMware 等虚拟机中，请检查**实际运行 Docker 的虚拟机**，而不是只检查物理宿主机。若物理 CPU 满足要求但虚拟 CPU 隐藏了 AVX，可在评估虚拟机迁移兼容性后选择透传 CPU 特性（如 PVE 的 CPU type `host`），关机并启动虚拟机后重新检查。配置不能为本身没有 AVX 的硬件增加真实指令集。

### Linux 内核兼容性

Docker/LXC 共享运行容器的 Linux 内核，不会通过 Debian 镜像替换宿主机内核。MongoDB 官方还记录了内核 6.19 至 7.0.13 与 TCMalloc 的兼容问题，9.0.x 在受影响环境下可能拒绝启动；应使用不受影响的受支持内核，或升级至 7.0.14 及以上并核对实际发行版支持情况。详情见[官方生产部署说明](https://www.mongodb.com/docs/manual/administration/production-notes/)及 [Community 支持平台](https://www.mongodb.com/docs/community-platform-support/)。

## 部署前检查

在运行 Docker 的 Linux 系统或虚拟机中执行：

```sh
uname -m
uname -r
lscpu
free -h
df -h
```

若为 x86_64，再检查 AVX（`avx2` 不等于此处的 `avx`）：

```sh
if grep -qw avx /proc/cpuinfo; then
    echo "AVX available; also verify the CPU model"
else
    echo "AVX missing: internal MongoDB is unsupported"
fi
```

若为 arm64，查看实际 CPU/SoC 型号的微架构规格，确认满足 ARMv8.2-A；不要在 ARM 上使用上述 AVX 判断。

可以进一步使用准备部署的镜像标签在目标机器上做一次独立二进制检查。以下示例使用 v4.0.0，不挂载现有配置、媒体目录或数据库，也不启动正常入口：

```sh
# 检查内置 MongoDB（使用镜像中与 mongod 配套的加载器和库）
docker run --rm --network none --entrypoint /opt/mongodb/loader \
    coolkid903/nas-tools:v4.0.0 --library-path /opt/mongodb/lib \
    /opt/mongodb/mongod --version

# 检查 Python 及部分原生依赖
docker run --rm --network none --entrypoint /app/.venv/bin/python3 \
    coolkid903/nas-tools:v4.0.0 -c 'import pymongo, valkey, lxml.etree, pydantic_core; print("imports OK")'
```

需要确认实际部署的标签时，将上述两个镜像名替换为相同目标标签。如果不使用内置 MongoDB，可跳过本地 mongod 检查，在数据库服务器上检查其 CPU 与内核。上述检查仅验证选定程序能够执行，并不能替代完整启动、数据库事务与业务检查。正式使用前请在新配置目录或备份副本上确认正常启动。

### 启动失败与旧硬件的处理

当日志出现 `Illegal instruction`、`SIGILL`、退出码 132（或 Supervisor 报进程被 SIGILL 终止）、数据库反复启动失败时，先检查 CPU 指令集和内核，而不是反复重建容器或删除数据库。上述现象也可能由其他原生程序或故障引起，请根据出错进程判断。

```sh
docker compose ps
docker compose logs --tail=200 nas-tools
```

如果 CPU 不满足内置 MongoDB 的要求（以下方案不会绕过数据库服务器本身的硬件要求）：

- 将 MongoDB 部署到符合要求的其他机器，在 NAS-Tools 的配置中**明确**设置 `mongodb.mode: external` 并配置可达的连接 URI。数据库必须支持应用所需的事务（副本集或分片集群），独立 standalone 实例不满足要求。建议使用与项目内置版本一致的受支持版本。外部 Valkey 可独立选择，仍可使用本地内置 Valkey。
- 新部署可先复制 [配置模板](../config/config.example.yaml) 到实际配置目录并按环境修改，再启动容器。已有部署先停写、备份，再按 [数据库迁移和备份恢复](database-storage.md) 切换；不要将旧数据目录交给不同 MongoDB 版本直接打开。
- 外部 MongoDB 不会在 NAS-Tools 主机执行 `mongod`，但不保证其他内置二进制兼容任意旧 CPU；仍需检查 Python、原生扩展及实际功能。
- 不要为了绕开 AVX 使用已停止维护的旧 MongoDB，或强行把 v4 数据卷用于 v3。尚未升级的 v3 用户可暂时保留原部署与原数据库，等待满足 v4 的条件。

外部连接示例（合并到实际配置文件中的相应节，地址、认证和 TLS 按实际情况填写）：

```yaml
mongodb:
  mode: external
  database: nastools
  uri: "mongodb://mongo.lan:27017/?replicaSet=rs0"
valkey:
  mode: internal
  db: 0
  prefix: "nastool:cache:v2:"
```

建议外部 MongoDB 开启认证并使用可信网络，避免公开数据库端口。需要用户名、密码文件与 TLS 时参考配置模板。

## 其他组件与资源需求

根据 [Dockerfile](../docker/Dockerfile)、[依赖清单](../pyproject.toml) 和 [v4.0.0 构建日志](https://github.com/Coolkids/nas-tools/actions/runs/53109659943)，镜像实际包含以下运行组件：

| 组件 | 与硬件相关的要求 |
| --- | --- |
| Python / FastAPI / Uvicorn、Nginx | Docker 使用 Debian 13 和 Python 3.15（v4.0.0 为 3.15.3）；本地运行需要 Python ≥ 3.14。原生 Python 扩展和预编译程序也须与目标 CPU 兼容，没有额外已验证的统一 AVX2/AVX-512 硬性要求。 |
| MongoDB 9.0.9 | 遵守上面的 CPU/内核条件，建议至少可使用两个 CPU 核心；WiredTiger 使用内存与磁盘缓存，应有可靠的本地存储。 |
| Valkey | Debian 13 软件包（v4.0.0 为 8.1.1），也可连接外部 Valkey。缓存数据与持久化重写会占用内存和磁盘；留出额外可用内存，避免 OOM。 |
| FFmpeg、7zip、rclone、RustFS CLI | 截图、解压及远程文件操作按需占用 CPU、内存和 I/O；依赖镜像中的对应架构构建。普通整理不要求独立显卡。使用 FUSE 挂载时另需运行环境支持及权限。 |
| anitopy-ml（可选） | 独立的 HTTP 推理服务，不包含于 NAS-Tools 镜像。模型/PyTorch 的 CPU 指令集、内存、模型存储及可选 GPU/CUDA 需按[独立部署说明](https://github.com/Coolkids/anitopy-ml/blob/main/docs/Docker%E5%AE%B9%E5%99%A8%E9%83%A8%E7%BD%B2.md)评估；不计入下表。 |

### 建议配置

下表是基于服务组成的**容量规划建议**，不是经旧硬件实测的绝对最低要求。CPU 和内存指运行本项目的可用资源，不含媒体服务器、下载器、索引器及 AI 推理服务；分离存储时为数据库服务器另行分配资源。

| 使用场景 | CPU | 可用内存 | 可用存储（不含媒体文件） |
| --- | --- | --- | --- |
| 小型个人库、较低并发，内置数据库和缓存 | 2–4 核 | 4 GiB 起 | 建议预留 20 GiB，配置卷使用 SSD |
| 日常部署、较多订阅及刮削任务 | 4 核及以上 | 8 GiB 及以上 | 建议预留 40 GiB 及以上，SSD |
| 大媒体库、频繁扫描/迁移或同机其他服务 | 按并发增加 | 16 GiB 及以上，按进程实际占用调整 | 按数据库、索引、日志、迁移暂存和备份规模规划 |

- 持久化 `/config`，内置 MongoDB 数据目录 `/config/db/mongodb`、Valkey 数据目录 `/config/cache/valkey` 需要可靠的读写权限。MongoDB 数据优先放本地 SSD 的 XFS 或 ext4 文件系统，避免把数据库直接放在普通 SMB/NFS 媒体共享上。
- 升级、迁移和备份时同时保留旧数据、新数据、索引、导出文件及临时数据所需的空间。媒体目录另行按实际大小规划；硬链接要求下载目录和媒体库处于同一文件系统和相同容器挂载内。
- Docker 内存限额需要覆盖所有实际运行进程、WiredTiger 缓存、Valkey 持久化、Python 工作负载和文件缓存。上述容量不是要把容器设置成固定硬上限；用 `docker stats`、数据库状态及宿主机指标观察峰值后调整。
- 目录监控较多时，检查宿主机 inotify 限制；媒体服务转码的 GPU 需求由相应服务决定。依赖外部服务时还应保证 Docker 网络、DNS、API 与数据库连接正常。
