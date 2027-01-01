# 旧版数据导出边界

基线提交为 `a1e8da7245eaae5fb611e37e2acfe8e7a68b057d`。在删除旧 ORM 和路由前冻结以下清单。

- routes.tsv 记录显式路由、方法、处理器和资源基类或装饰器。框架隐式 OPTIONS、HEAD 及动态文档路径不计入。
- actions.tsv 记录 WebAction 的操作名和处理器。权限、参数和返回格式以基线提交为准。
- schema.json 记录 43 张模型表和 4 张调度表的字段名、主键顺序。辅助 SQLite 库单独枚举。

导出器独立安装本目录 requirements.txt，无需导入 NAS Tools。请先在隔离副本上演练导出、导入和回退。先备份旧配置、密钥与原库，确认所有写入者停止，提供原版配置及其同目录的辅助文件。远程库使用只读账号。输出目录必须尚不存在，父目录应受限且空间充足。

```sh
python migration/legacy/export.py --offline --config /snapshot/config.yaml --output /backup/export-001
```

每张表按稳定顺序写一份 JSONL，二进制列用带 binary 标签的 Base64 对象封装。任务正文仅按字节保存，不反序列化。辅助库缺失时不创建。输出含账号、密钥及业务数据，需要与原库同等保护。只有含完整 manifest.json 的包才可交给后续校验器。失败时保留不完整目录供排查，重试时指定新目录。此导出不能替代原生备份。

新版环境可使用 `python -m migration.stage --config /path/to/new/config.yaml --package /backup/export-001` 导入隔离的空目标库。导入前验证全部源文件，按包指纹和表内行号续写，回读各集合重算摘要。verified 只表示原始数据暂存校验通过，不代表业务转换完成。禁止将该标记当成可上线状态。

对已验证的暂存包运行 `python -m migration.convert --config /path/to/new/config.yaml --package /backup/export-001`。转换器按旧表名小写建立集合，tasks、reservations 分别改为 transfer_tasks、transfer_reservations。业务字段名统一小写，保留原始 ID 和复合主键。旧维护历史、迁移标记和调度器内容进入 archive_ 前缀集合，不执行序列化代码。转换同时建立唯一约束并按源自增位置和最大主键初始化计数器。converted 状态仍然禁止应用接管，不能手工修改标记绕过验收。

转换完成后使用 `python -m migration.activate --offline` 逐条核验。正式切换还需显式指定 `--activate`。完整命令、备份位置和中断恢复见[迁移步骤](../../docs/database-storage.md)。
