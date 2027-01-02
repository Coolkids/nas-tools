"""下载器读请求与任务状态。仅跟踪生效客户端，不探测候选配置。"""
import asyncio
import time
import weakref
from threading import Lock

from app.alerts import alerts, digest, network

_clients = weakref.WeakValueDictionary()
_lock = Lock()


def register(client, config):
    client.alert_scope = None
    if config or not client._client_config:
        return
    if client.schema in ("qbittorrent", "transmission", "aria2") and not (client.host and client.port):
        return
    client.alert_scope = digest(client.schema, sorted(client._client_config.items()))
    client.last_request = 0
    with _lock:
        _clients[client.schema] = client
    with alerts.lock:
        for row in tuple(alerts.active.values()):
            if (row["source"] == "downloader" and row["resolution"] == "auto"
                    and row["target"] == client.client_type and row["_scope"] != client.alert_scope):
                alerts._close(row, "retired")


def result(client, sequence, error=None):
    scope = getattr(client, "alert_scope", None)
    if not scope:
        return
    client.last_request = time.monotonic()
    if error is None:
        alerts.success("downloader", scope, sequence)
    else:
        network("downloader", scope, sequence, error, needed=2, target=client.client_type,
                advice="检查下载器服务和凭据。连续两次已认证请求成功后自动恢复。")


def tasks(client, torrents):
    scope = getattr(client, "alert_scope", None)
    if not scope or not alerts.running:
        return
    for torrent in torrents or ():
        if client.schema == "qbittorrent":
            identity = torrent.get("hash") if isinstance(torrent, dict) else getattr(torrent, "hash", None)
            state = torrent.get("state") if isinstance(torrent, dict) else getattr(torrent, "state", None)
            failed = state in ("error", "missingFiles")
        elif client.schema == "aria2":
            if not isinstance(torrent, dict):
                continue
            identity = torrent.get("gid")
            failed = torrent.get("status") == "error"
        elif client.schema == "pikpak":
            identity = torrent.get("id")
            failed = torrent.get("phase") == "PHASE_TYPE_ERROR"
        else:
            identity = getattr(torrent, "id", None)
            failed = getattr(torrent, "error", None) == 3
        if not identity:
            continue
        key = digest(scope, identity)
        with alerts.lock:
            if failed and key not in alerts.failed_tasks:
                alerts.failed_tasks[key] = True
                if len(alerts.failed_tasks) > 4096:
                    alerts.failed_tasks.popitem(last=False)
                alerts.fail("downloader", key, "TASK_FAILED", "下载任务失败", stage="task",
                            target=client.client_type + " · " + key[:8],
                            advice="核对任务状态、文件和下载目录。清除告警不会修改下载任务。")
            elif not failed and alerts.failed_tasks.pop(key, None):
                alerts.changed.set()


def _probe(client):
    if client.schema in ("aria2", "client115", "pikpak"):
        client.get_status()
    elif client.schema == "qbittorrent":
        if client.qbc is None:
            client.connect()
        else:
            client.get_status()
    elif client.trc is None:
        client.connect()
    else:
        client.get_status()


async def monitor():
    while True:
        await asyncio.sleep(15)
        with _lock:
            clients = list(_clients.values())
        for client in clients:
            if (time.monotonic() - client.last_request >= 60
                    and alerts.current("downloader", client.alert_scope)):
                client.last_request = time.monotonic()
                try:
                    await asyncio.to_thread(_probe, client)
                except Exception as error:
                    result(client, time.monotonic_ns(), error)
