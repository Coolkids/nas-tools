"""同步媒体服务器 SDK 的工作线程入口。"""

import time
from types import SimpleNamespace


class MediaDb:
    @staticmethod
    def _call(operation):
        from app.runtime.lifecycle import runtime
        return runtime.service(lambda r: operation(r.storage.media)).result()

    def acquire_sync_lease(self, server_type, lease_seconds=60):
        return self._call(lambda repo: repo.acquire(str(server_type or "").strip(), lease_seconds))

    def renew_sync_lease(self, lease, lease_seconds=60):
        return self._call(lambda repo: repo.heartbeat(lease, lease_seconds))

    def release_sync_lease(self, lease, status="FAILED"):
        return self._call(lambda repo: repo.heartbeat(lease, 0, status))

    def write_sync_batch(self, lease, items):
        start = time.monotonic()
        count = self._call(lambda repo: repo.write(lease, items))
        elapsed = time.monotonic() - start
        metrics = lease.setdefault("_sync_metrics", {})
        metrics["batch_count"] = metrics.get("batch_count", 0) + 1
        metrics["last_transaction_seconds"] = elapsed
        metrics["longest_transaction_seconds"] = max(metrics.get("longest_transaction_seconds", 0), elapsed)
        return count

    def publish_sync_generation(self, lease, movie_count, series_count):
        return self._call(lambda repo: repo.publish(lease, int(movie_count), int(series_count)))

    def cleanup_sync_generations(self, lease, batch_size=500, generation_id=None):
        return self._call(lambda repo: repo.cleanup(lease, max(1, int(batch_size)), generation_id))

    def exists(self, server_type, title, year, tmdbid):
        return self._call(lambda repo: repo.exists(server_type, title, year, tmdbid))

    def get_statistics(self, server_type):
        row = self._call(lambda repo: repo.stats.find_one({"server": server_type}))
        if row:
            return SimpleNamespace(**{k.upper(): v for k, v in row.items() if k != "_id"})

    def recover_stale_sync_jobs(self):
        servers = self._call(lambda repo: repo.stale())
        results = []
        for server in servers:
            lease = self.acquire_sync_lease(server, lease_seconds=3600)
            if not lease:
                continue
            try:
                removed = self.cleanup_sync_generations(lease)
                status = "INTERRUPTED"
                error = None
            except Exception as exception:
                removed = 0
                status = "CLEANUP_PENDING"
                error = str(exception)[:500]
            try:
                self.release_sync_lease(lease, status=status)
            except Exception as exception:
                error = str(exception)[:500]
                status = "RECOVERY_REQUIRED"
            results.append({"server": server, "status": status,
                            "removed_rows": removed, "error": error})
        return results
