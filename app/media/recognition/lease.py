"""可续期且带栅栏的缓存租约，并可协作取消实际 I/O。"""

from threading import RLock
import sys
import time
import uuid
import weakref

from app.runtime.periodic import Periodic
from app.media.recognition.budget import CancellationReason


_paused_stores, _state_lock = weakref.WeakSet(), RLock()


def pause_refreshes(store):
    with _state_lock:
        _paused_stores.add(store)
    module = sys.modules.get("app.media.recognition.refresh_worker")
    if module is not None:
        module.cancel_refreshes(store)


def resume_refreshes(store):
    with _state_lock:
        _paused_stores.discard(store)


def refresh_paused(store):
    with _state_lock:
        return store in _paused_stores


class CacheLease:
    def __init__(self, store, namespace, key, budget, *, allowed=lambda: True, seconds=30):
        self.store, self.namespace, self.key, self.budget = store, namespace, key, budget
        self.allowed, self.seconds = allowed, seconds
        self.owner, self.fence = uuid.uuid4().hex, None
        self.lost = False
        self.heartbeat = None

    def __enter__(self):
        self.budget.check()
        if not self.allowed():
            return self
        self.fence = self.store.lease_acquire(self.namespace, self.key, self.owner, self.seconds)
        if self.fence:
            self.renew_at = time.monotonic()+self.seconds/3
            try:
                self.heartbeat = Periodic(.05, self._watch)
            except Exception:
                self.__exit__()
                raise
        return self

    def _watch(self):
        if self.budget.cancellation.reason is not None:
            return False
        try:
            if not self.allowed():
                raise RuntimeError("refresh_disabled")
            if time.monotonic() >= self.renew_at:
                if not self.store.lease_renew(self.namespace, self.key, self.owner, self.fence, self.seconds):
                    raise RuntimeError("lease_lost")
                self.renew_at = time.monotonic()+self.seconds/3
        except Exception:
            self.lost = True
            self.budget.cancellation.cancel(CancellationReason.USER_CANCELLED)
            return False

    def check(self):
        self.budget.check()
        if self.lost or not self.fence or not self.allowed():
            raise RuntimeError("refresh_lease_unavailable")

    def __exit__(self, *_args):
        if self.heartbeat:
            self.heartbeat.stop()
        if self.fence:
            try:
                self.store.lease_release(self.namespace, self.key, self.owner, self.fence)
            except Exception:
                pass  # 租约过期后，过期所有者无法通过栅栏发布结果。
