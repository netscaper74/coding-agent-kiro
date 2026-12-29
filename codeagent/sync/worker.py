"""Single background worker: runs syncs one at a time, coalescing duplicate requests.

Webhooks, the safety-net poll and manual triggers all enqueue here, so two syncs of the
same repository never run at the same time.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone

log = logging.getLogger("sync")
ALL = "*"


class SyncWorker:
    def __init__(self, run_fn, after_first_run=None):
        self._run = run_fn                 # run_fn(only: list[str] | None, trigger: str) -> dict
        self._after_first = after_first_run
        self._cond = threading.Condition()
        self._pending: dict[str, str] = {}  # name -> trigger (ALL = everything)
        self._order: deque[str] = deque()
        self.running: dict | None = None
        self.history: deque[dict] = deque(maxlen=50)
        self._thread: threading.Thread | None = None
        self._first_done = False

    def enqueue(self, names: list[str] | None, trigger: str) -> None:
        with self._cond:
            for name in (names or [ALL]):
                if ALL in self._pending:
                    break
                if name == ALL:
                    self._pending.clear()
                    self._order.clear()
                if name not in self._pending:
                    self._order.append(name)
                # a webhook outranks a poll for the same repo (it is what people are waiting for)
                if self._pending.get(name) != "webhook":
                    self._pending[name] = trigger
            self._cond.notify()

    def pending(self) -> dict[str, str]:
        with self._cond:
            return dict(self._pending)

    def _take(self) -> tuple[list[str] | None, str]:
        with self._cond:
            while not self._order:
                self._cond.wait()
            if ALL in self._pending:
                trigger = self._pending[ALL]
                self._pending.clear()
                self._order.clear()
                return None, trigger
            # batch everything with the same trigger
            first = self._order[0]
            trigger = self._pending[first]
            names = [n for n in self._order if self._pending[n] == trigger]
            for n in names:
                self._order.remove(n)
                del self._pending[n]
            return names, trigger

    def process_one(self) -> dict:
        names, trigger = self._take()
        self.running = {"only": names, "trigger": trigger, "started_at": datetime.now(timezone.utc).isoformat()}
        t0 = time.time()
        try:
            run = self._run(names, trigger)
            result = {"ok": bool(run.get("ok")), "repos": [r["name"] for r in run.get("repos", [])]}
        except Exception as exc:
            log.exception("Sync failed")
            result = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
        self.history.appendleft({**self.running, **result, "seconds": round(time.time() - t0, 1)})
        self.running = None
        if not self._first_done:
            self._first_done = True
            if self._after_first:
                try:
                    self._after_first()
                except Exception:
                    log.exception("Post-first-run hook failed")
        return result

    def start(self) -> None:
        def loop():
            while True:
                self.process_one()
        self._thread = threading.Thread(target=loop, name="sync-worker", daemon=True)
        self._thread.start()

    def start_poll(self, interval: int) -> None:
        if interval <= 0:
            return

        def poll():
            while True:
                time.sleep(interval)
                self.enqueue(None, "poll")
        threading.Thread(target=poll, name="sync-poll", daemon=True).start()
