# 数据库迁移和备份恢复

本机容器已用 SQLite 副本演练离线切换和旧卷回退。正式升级前请用自己的数据副本演练，保留旧镜像、旧库原生备份、原配置及全部密钥。

## 运行配置

持久挂载整个 `/config`。内置 MongoDB Community 9.0.9 使用 `/config/db/mongodb` 和单节点副本集，运行版本记录在 `/config/db/mongodb-runtime.json`。目前没有自动升级流程。内置 Valkey 使用 `/config/cache/valkey`。这两个服务分别由 `mongodb.mode` 和 `valkey.mode` 控制，允许混用内置与外部服务。见[配置模板](../config/config.example.yaml)及[外部连接示例](../ARCHITECTURE_MIGRATION.md)。

外部 MongoDB 建议使用专用副本集数据库，应用账号需要在该库执行事务、创建索引、列出集合、读取数据库统计、创建和重命名集合及替换目标集合。备份恢复依赖同库改名及集合 UUID。对权限受限的托管服务、分片集群，需单独验证这些能力。外部 Valkey 需要允许配置前缀内的读写、过期、扫描和脚本。每个配置目录仅运行一个应用实例。

## 从旧版升级

Docker 普通启动会检查旧配置。缺少 `mongodb` 或 `valkey` 时使用对应的内置服务，已有连接设置继续使用。更新前请先停掉旧容器和其他写入者，并备份整个配置卷及数据库。容器依次导出、暂存、转换、验收，完成后才切换配置并启动应用。迁移包保存在 `db/upgrade-v1/export`，原数据库与原配置备份可用于回退。导出包含业务数据与凭据，请与配置卷使用相同的访问控制。

迁移中断后可保留现有目录和目标库，并重启容器继续。若校验失败，请根据日志排查源库、原主密钥及目标连接。以下步骤适用于手动迁移、只读验收和预先准备外部目标库。

1. 先在旧版完成旧库结构升级，排空识别暂存、文件任务及维护任务，停止所有写入者。完整复制配置目录，包含隐藏文件和辅助 SQLite 数据库。远程数据库另做原生备份。
2. 使用独立的[旧库导出器](../migration/legacy/README.md)导出 SQLite、MySQL、MariaDB 或 PostgreSQL。将导出包只读挂载为 `/backup/export-001`。敏感材料按原库权限保护。
3. 保留原 `/config/config.yaml`，在相同目录复制出 `config.next.yaml`。保留业务设置，删除旧 `database` 节，旧 `cache` 节只保留 `ttl_seconds`。明确配置 `mongodb` 和 `valkey` 两节。建议使用分行 YAML，包含 `::/0` 的 IPv6 值请加引号。使用空目标数据库，保留原 `.recognition-master.key` 或传入原 `NASTOOL_RECOGNITION_MASTER_KEY`。
4. 使用新版容器时，将 `NASTOOL_CONFIG` 指向 `/config/config.next.yaml`，容器命令设为 `storage-only`。不暴露业务端口。通过容器终端在仓库根目录执行以下命令，使用镜像内的虚拟环境。内置服务需先执行就绪初始化。

```sh
/app/.venv/bin/python3 -m app.storage.ready
/app/.venv/bin/python3 -m migration.stage --config /config/config.next.yaml --package /backup/export-001
/app/.venv/bin/python3 -m migration.convert --config /config/config.next.yaml --package /backup/export-001
/app/.venv/bin/python3 -m migration.activate --offline --config /config/config.next.yaml --package /backup/export-001
```

最后一条仅执行验收，打印迁移包摘要、旧库类型、各表记录数。验收会从原导出包重新读取并逐条对照业务文档，检查序列、索引、缺集关联、活动媒体统计、识别事件及凭据。任何失败都应保持停写，按失败阶段处理。重复执行暂存或转换必须使用相同的包和对应阶段的目标库。

5. 确认报告和目标库后，显式指定要替换的正式配置。此命令会再次验收，备份原配置到 `db/before-migration-<包摘要>.yaml`，写入实例绑定并原子替换正式配置，最后在同一事务中提交数据库就绪标志和迁移状态。

```sh
/app/.venv/bin/python3 -m migration.activate --offline --config /config/config.next.yaml --package /backup/export-001 --activate /config/config.yaml
```

如果切换在 `binding` 阶段中断，保持文件不变并重跑最后一条命令。不得手工修改数据库状态或删除实例绑定。切换成功后停止迁移容器，使用正式配置启动正常容器，移除 `storage-only` 参数。应用启动会恢复任务并启动调度，演练时应隔离真实下载器、通知和媒体目录。

6. 新版尚未写入时，可以停机后使用完整旧配置副本、旧镜像和原库回退。发生新写入后，应先保存 MongoDB 备份并核对增量、文件及下载器状态。没有自动反向迁移。目标库的暂存和历史归档集合会保留，不随业务备份导出。

## MongoDB 业务备份

管理员发起备份后，应用按同一个 MongoDB 读取快照将固定业务集合写入 ZIP，按集合记录 BSON 数量和 SHA-256。快照过期会使备份失败，长时间备份应同时安排服务端原生备份。归档不包含媒体文件、Valkey、主密钥、配置文件、迁移暂存和维护任务本身。另行备份配置目录和外部密钥，切勿将正在运行的 MongoDB 数据目录直接复制当作一致性备份。

只恢复来自可信来源的本版 ZIP。摘要不能证明归档来源。上传上限为 100 GiB，解压数据上限为 200 GiB，代理可能另有限制。上传和备份放在配置目录的 `.maintenance` 下，启动时清理超过 30 天的文件。及时下载并保存在其他存储上。

1. 先停止其他写入者，确认目标和可用空间。恢复期间需要同时容纳现有数据、上传文件、临时集合及其索引、恢复前备份。
2. 上传并检查归档。检查成功后 10 分钟内确认替换。应用请求重启，在开始业务前重验上传文件，建立和回读临时集合并保存当前业务备份。准备失败不会替换原集合。
3. 发布按集合执行，整库切换不具备单事务原子性。中断时应用根据维护记录中的 UUID 核对已切换集合并续作。恢复前备份损坏、集合身份不匹配时拒绝启动，需保持停写并保留原卷和维护文件排查。
4. 恢复后缓存前缀和登录会话更新，需要重新登录。检查媒体索引、订阅、未完成任务和通知配置。旧 SQL 备份需先在隔离旧环境还原，再走导出和迁移流程。

## 运行与验收

在数据库管理页核对实际节点、数据库名、运行版本及内置或外部模式。离线切换完成后可下载迁移报告，包含源类型、导出包摘要和已校验行数。缓存管理页显示 Valkey 目标、逻辑库与 TLS 状态。连接参数只在配置文件修改，重建容器后生效，网页不提供在线切库。

升级后浏览器需重新登录。MongoDB 备份 ZIP 与旧 SQL 导出包用途不同。上传的 ZIP 检查通过后，恢复确认凭证有效期为 10 分钟。确认后服务重启，在接收请求前校验文件、备份当前库并发布新集合。重新登录后可下载最近一次成功恢复的报告和恢复前备份。备份与上传文件在启动时清理超过 30 天的条目，应另行保存长期副本。

发布附件中的 nastools-release.json 记录前后端提交、镜像摘要及 uv.lock 摘要。nastools-migration.zip 包含独立旧库导出器、配置模板和操作文档。导入、转换与激活命令使用配套镜像运行。构建非主分支时须分别指定前后端已推送的提交。
