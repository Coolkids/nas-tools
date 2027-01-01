"""使用临时副本集验证事务边界、维护恢复和并发协调。"""
from concurrent.futures import ThreadPoolExecutor

import pytest
from pymongo.errors import DuplicateKeyError


def test_snapshot_and_rollback(database):
    with database() as writer:
        writer.insert("system_dict", id=901, name="初始")
    with database(read_only=True) as reader:
        assert reader.get("system_dict", 901).name == "初始"
        with database() as writer:
            writer.update("system_dict", {"_id": 901}, {"name": "提交"})
        assert reader.get("system_dict", 901).name == "初始"
    with pytest.raises(DuplicateKeyError):
        with database() as writer:
            writer.update("system_dict", {"_id": 901}, {"name": "撤销"})
            writer.insert("system_dict", id=901)
    with database(read_only=True) as reader:
        assert reader.get("system_dict", 901).name == "提交"


def test_concurrent_ids(storage):
    from app.runtime.lifecycle import runtime
    from app.storage.documents import reserve_ids

    def allocate(_):
        return runtime.service(lambda r: reserve_ids(r.storage.database, "probe", 8)).result()

    with ThreadPoolExecutor(8) as pool:
        ids = sorted(i for batch in pool.map(allocate, range(64)) for i in batch)
    assert ids == list(range(ids[0], ids[0] + 512))


def test_interrupted_maintenance(storage, tmp_path):
    from app.db.maintenance import initialize_maintenance
    from app.runtime.lifecycle import runtime

    async def exercise(resources):
        db = resources.storage.database
        jobs = db.maintenance_jobs
        await initialize_maintenance(db, tmp_path, "test")
        await jobs.insert_one(dict(_id="first", job_id="first", kind="backup", busy=True))
        with pytest.raises(DuplicateKeyError):
            await jobs.insert_one(dict(_id="second", busy=True))
        await initialize_maintenance(db, tmp_path, "test")
        job = await jobs.find_one({"_id": "first"})
        assert job["status"] == "INTERRUPTED" and not job["busy"]

    runtime.service(exercise).result(20)


def test_scheduler_recovery(storage):
    from app.db.scheduler import PersistentBackgroundScheduler
    stamps = []
    for _ in range(2):
        scheduler = PersistentBackgroundScheduler("main")
        scheduler.start(paused=True)
        try:
            job = scheduler.add_interval_job("app.db:init_db", id="test", seconds=60)
            scheduler.reconcile_jobs()
            assert job.max_instances == 1
            stamps.append(job.next_run_time)
        finally:
            scheduler.shutdown()
    assert stamps[0] == stamps[1]


def test_media_lease(storage):
    from app.db.media_db import MediaDb
    media = MediaDb()
    lease = media.acquire_sync_lease("test")
    assert lease and media.renew_sync_lease(lease)
    assert media.acquire_sync_lease("test") is None
    assert media.write_sync_batch(lease, [dict(id="1", type="Movie", title="test")]) == 1
    assert media.publish_sync_generation(lease, 1, 0)["total_count"] == 1
    media.cleanup_sync_generations(lease)
    assert media.release_sync_lease(lease)
    assert not media.renew_sync_lease(lease)


def test_resume_and_verify(storage, tmp_path):
    import hashlib
    from migration.stage import stage_table
    from app.runtime.lifecycle import runtime

    path = tmp_path / "probe.jsonl"
    data = b"".join(b'{"id":%d}\n' % i for i in range(1, 302))
    path.write_bytes(data)
    entry = dict(file=path.name, rows=301, columns=["id"], sha256=hashlib.sha256(data).hexdigest())

    async def exercise(resources):
        db = resources.storage.database
        control = db.probe_control
        await control.insert_one(dict(_id="probe", offset=250, package="test"))
        # 模拟批次落库后、更新断点前中断，续传时不能重复写入。
        await db.legacy_probe.insert_many([dict(_id=i, row=dict(id=i)) for i in range(1, 261)])
        await stage_table(db, tmp_path, "probe", entry, control, "test")
        assert await db.legacy_probe.count_documents({}) == 301
        assert (await control.find_one({"_id": "probe"}))["verified"]
        await db.legacy_probe.update_one({"_id": 10}, {"$set": {"row.id": 0}})
        with pytest.raises(ValueError, match="回读摘要"):
            await stage_table(db, tmp_path, "probe", entry, control, "test")

    runtime.service(exercise).result(15)
