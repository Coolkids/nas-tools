# v4 发行前检查

v4.0.0 是 FastAPI、MongoDB 和 Valkey 的首个大版本。旧版本继续通过后端 `v3` 分支、前端 `v2` 分支及此前发布的标签访问。v4 工作流只推送 `latest`、`v4`、`v4.x.x` 和 `4.x.x` 镜像标签。

## 检查版本与构建

1. 核对后端的 `version.py`、`pyproject.toml` 和 `uv.lock`。在后端根目录执行 `python3 .github/scripts/release-version.py` 和 `uv lock --check`。
2. 核对前端 `package.json` 和 `package-lock.json` 的版本与后端一致。使用 Node.js 26 执行 `npm ci` 和 `npm run build`。
3. 确认候选镜像能在隔离配置卷上启动，`/index` 返回健康状态，前端登录页可用。用 v3 配置和数据库副本演练迁移、重启及回退。
4. 前端版本提交推送到 `main` 后，前端工作流会构建并发布 ZIP。等待前端发布成功，记下对应的提交。
5. 后端候选提交推送到 `main` 后，运行 Actions 中的 **构建与发布 NAS-Tools**，将 `frontend_ref` 设为匹配的前端提交，不勾选 `publish`。确认 amd64 和 arm64 均构建成功。
6. 使用相同的前后端提交重新运行工作流并勾选 `publish`。核对 GitHub Release 中的前后端提交、镜像摘要和迁移工具附件。若构建前后 `main` 已移动，请重新核对候选提交。

## v3 回退

部署前保留 v3 镜像标签、原配置卷的备份和旧库原生备份。回退时停掉 v4 实例，将原配置和原库交给原 v3 镜像。升级后新增的数据需单独核对。具体步骤见[数据库迁移和备份恢复](database-storage.md)。
