"""Cooperative priority at I/O boundaries. Never wait under disk_lock or a DB writer."""
import logging
from collections import Counter
from contextlib import contextmanager
from threading import Lock
from time import monotonic

from . import playback

RECOVERY, MANUAL, SCAN, COVER, LOW = range(5)
log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self):
        self.lock = Lock()
        self.claims = Counter()
        self.low_priority = Lock()

    @contextmanager
    def claim(self, priority, *roots, skip_busy=False):
        keys = [(rid, priority) for rid in set(roots)]
        with self.lock:
            if skip_busy and any(self._busy(priority, rid) for rid in roots):
                keys = []
            self.claims.update(keys)
        try:
            yield bool(keys)
        finally:
            with self.lock:
                for key in keys:
                    self.claims[key] -= 1
                    if not self.claims[key]:
                        del self.claims[key]

    def busy(self, priority, rid):
        # Playback and the two cover consumers share a global decoder budget.
        # Walks and recovery reserve I/O only on the roots they touch.
        if priority == LOW and playback.activity.active():
            return True
        with self.lock:
            return self._busy(priority, rid)

    def _busy(self, priority, rid):
        return any(level < priority and (root == rid or root is None or
                       (priority == LOW and level in (MANUAL, COVER)))
                       for root, level in self.claims)

    def wait(self, priority, rid, stop):
        while self.busy(priority, rid):
            if stop.wait(.05):
                return False
        return not stop.is_set()

    @staticmethod
    def rescan(scans, *roots):
        for rid in dict.fromkeys(roots):
            scans.add(rid, automatic=True, changed=True)


def shutdown(workers, timeout=4):
    """Signal every worker before waking sleepers. All joins share one deadline."""
    deadline = monotonic() + timeout
    for worker in workers:
        worker.stop.set()
    for worker in workers:
        if hasattr(worker, "wake_for_stop"):
            worker.wake_for_stop()
    threads = [thread for worker in workers for thread in
               getattr(worker, "threads", [getattr(worker, "thread", None)]) if thread]
    for thread in threads:
        thread.join(max(0, deadline - monotonic()))
        if thread.is_alive():
            log.warning("后台线程 %s 在 %.2f 秒内未退出", thread.name, timeout)
    return [t for t in threads if t.is_alive()]
