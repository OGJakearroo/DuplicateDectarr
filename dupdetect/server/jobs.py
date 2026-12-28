"""One background thread that does all the work, one job at a time.

Checks and file moves never overlap, so a check can't see half of a move, and two moves can't
get in each other's way.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable

from ..engine.ioutil import Cancelled, describe_error
from ..engine.scanner import ScanProgress
from .store import Index

log = logging.getLogger("dupdetect.jobs")


class JobFailed(Exception):
    """Ends a job with a message for the user, without a stack trace in the log."""


class Job:
    def __init__(self, kind: str, title: str, fn: Callable[["Job"], str]) -> None:
        self.kind, self.title, self.fn = kind, title, fn
        self.id = f"{time.time_ns():x}"
        self.cancel = threading.Event()
        self.state = "queued"
        self.message = ""
        self.progress: dict = {}
        self.results: list[dict] = []       # per file, for moves
        self.started = self.finished = 0.0
        self.done = threading.Event()

    def on_scan(self, p: ScanProgress) -> None:
        self.progress = {"phase": p.phase, "done": p.done, "total": p.total, "current": p.current, "eta": p.eta_s}

    def on_item(self, n: int, total: int, current: str, phase: str = "") -> None:
        self.progress = {"phase": phase or self.title, "done": n, "total": total, "current": current, "eta": None}

    def to_json(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state, "message": self.message,
                "progress": self.progress, "started": self.started, "finished": self.finished,
                "results": self.results}


class Runner:
    def __init__(self, index: Index, due: Callable[[], float | None], on_due: Callable[[], None]) -> None:
        """``due``: when the next scheduled check is; ``on_due`` queues it."""
        self.index, self._due, self._on_due = index, due, on_due
        self._cond = threading.Condition()
        self._queue: deque[Job] = deque()
        self.current: Job | None = None
        self._recent: deque[Job] = deque(maxlen=20)
        self._stopping = False
        self._thread = threading.Thread(target=self._loop, name="jobs", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(self, kind: str, title: str, fn: Callable[[Job], str], *, once: bool = False) -> Job:
        """``once``: if such a job is already waiting, return that one instead."""
        with self._cond:
            if self._stopping:
                raise JobFailed("The app is shutting down")
            if once:
                for j in self._queue:
                    if j.kind == kind:
                        return j
            job = Job(kind, title, fn)
            self._queue.append(job)
            self._cond.notify_all()
            return job

    def pending(self) -> list[Job]:
        with self._cond:
            return ([self.current] if self.current else []) + list(self._queue)

    def find(self, job_id: str) -> Job | None:
        with self._cond:
            every = [*self._queue, *self._recent] + ([self.current] if self.current else [])
        return next((j for j in every if j.id == job_id), None)

    def alive(self) -> bool:
        return self._thread.is_alive()

    def wake(self) -> None:
        """The schedule changed."""
        with self._cond:
            self._cond.notify_all()

    def stop(self, timeout: float) -> bool:
        """Finish the file that is being moved, then stop. False if it didn't stop in time."""
        with self._cond:
            self._stopping = True
            waiting = [j for j in self._queue if j.kind not in ("check", "startup")]
            self._queue.clear()
            if self.current:
                self.current.cancel.set()
            self._cond.notify_all()
        for job in waiting:                 # the user confirmed these, so say that they didn't happen
            log.warning("%s: not started, because the app was stopped", job.title)
            job.started = job.finished = time.time()
            job.state, job.message = "cancelled", "Not started: the app was stopped"
            try:
                self.index.add_job(job.kind, job.title, job.state, job.message, job.started, job.finished)
            except Exception:  # noqa: BLE001
                log.exception("Could not save the job history")
            job.done.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        return not self._thread.is_alive()

    # --- the thread ---------------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    due = self._due()
                    left = 30.0 if due is None else due - time.time()
                    if left <= 0:
                        break
                    self._cond.wait(min(left, 30.0))
                if self._stopping:
                    return
                job = self.current = self._queue.popleft() if self._queue else None
            if job is None:
                self._on_due()
                continue
            self._run(job)

    def _run(self, job: Job) -> None:
        job.started, job.state = time.time(), "running"
        try:
            state, message = "done", job.fn(job)
        except Cancelled:
            state, message = "cancelled", "Stopped"
        except JobFailed as e:
            state, message = "failed", str(e)
            log.warning("%s: %s", job.title, e)
        except Exception as e:  # noqa: BLE001 - the thread must survive
            state, message = "failed", describe_error(e)
            log.exception("%s failed", job.title)
        job.message, job.finished = message, time.time()
        try:
            self.index.add_job(job.kind, job.title, state, message, job.started, job.finished)
        except Exception:  # noqa: BLE001
            log.exception("Could not save the job history")
        with self._cond:
            job.state, self.current = state, None
            self._recent.append(job)
        job.done.set()
