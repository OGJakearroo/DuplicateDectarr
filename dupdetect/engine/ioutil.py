"""Timeouts, retries and friendly error messages for slow or flaky shares.

A blocked SMB call cannot be interrupted from Python, so every filesystem call
runs on a short-lived daemon thread. The caller waits for it while watching for
cancel and for a stall (no progress for ``stall_timeout`` seconds). On a stall
or cancel the caller moves on immediately and the stuck thread is abandoned; it
exits when the OS finally returns.
"""
from __future__ import annotations

import errno
import threading
import time
from collections import defaultdict
from typing import Callable, TypeVar

from . import paths

T = TypeVar("T")


class IOTimeout(OSError):
    pass


class Cancelled(Exception):
    pass


class ShareDown(OSError):
    pass


class Watch:
    """Passed to IO functions; call ``tick()`` after each chunk of work."""

    __slots__ = ("last", "abandoned", "bytes")

    def __init__(self) -> None:
        self.last = time.monotonic()
        self.abandoned = False
        self.bytes = 0

    def tick(self, nbytes: int = 0) -> None:
        if self.abandoned:
            raise Cancelled()
        self.bytes += nbytes
        self.last = time.monotonic()


STUCK = "io-call, given up"


def stuck_calls() -> int:
    """Calls that were given up on but still wait for the system, e.g. on a dead NFS server."""
    return sum(t.name == STUCK for t in threading.enumerate())


def run_io(fn: Callable[[Watch], T], *, stall_timeout: float, cancel: threading.Event | None = None,
           poll: float = 0.05) -> T:
    watch = Watch()
    box: dict = {}
    done = threading.Event()

    def target() -> None:
        try:
            box["v"] = fn(watch)
        except BaseException as e:  # noqa: BLE001 - re-raised in the caller
            box["e"] = e
        finally:
            done.set()

    th = threading.Thread(target=target, daemon=True, name="io-call")
    th.start()
    while not done.wait(poll):
        if cancel is not None and cancel.is_set():
            watch.abandoned = True
            th.name = STUCK
            raise Cancelled()
        if time.monotonic() - watch.last > stall_timeout:
            watch.abandoned = True
            th.name = STUCK
            raise IOTimeout(f"No response from the file server for {stall_timeout:.0f} s")
    if "e" in box:
        raise box["e"]
    return box["v"]


# Windows error codes that are worth one retry (network blips, locks).
TRANSIENT_WINERRORS = {
    32,    # sharing violation (file in use)
    33,    # lock violation
    51, 53, 54, 59, 64, 65, 121, 1231, 1232, 1236, 1130, 2250,
}
NETWORK_WINERRORS = {51, 53, 54, 59, 64, 65, 67, 121, 1222, 1231, 1232, 1236, 2250}


# The same for Linux. EIO is what a CIFS or "soft" NFS mount reports when the server is gone.
NETWORK_ERRNOS = {getattr(errno, n) for n in (
    "EIO", "ETIMEDOUT", "EHOSTDOWN", "EHOSTUNREACH", "ENETDOWN", "ENETUNREACH", "ENETRESET", "ECONNRESET",
    "ECONNABORTED", "ECONNREFUSED", "ENOTCONN", "ESHUTDOWN", "ESTALE", "EREMOTEIO") if hasattr(errno, n)}
TRANSIENT_ERRNOS = NETWORK_ERRNOS | {errno.EAGAIN, errno.EBUSY, errno.EINTR}


def _has_code(e: BaseException, winerrors: set[int], errnos: set[int]) -> bool:
    if not isinstance(e, OSError):
        return False
    if getattr(e, "winerror", None):
        return e.winerror in winerrors
    return not paths.WINDOWS and e.errno in errnos


def is_transient(e: BaseException) -> bool:
    return isinstance(e, IOTimeout) or _has_code(e, TRANSIENT_WINERRORS, TRANSIENT_ERRNOS)


def is_network_error(e: BaseException) -> bool:
    if isinstance(e, (IOTimeout, ShareDown)):
        return True
    return _has_code(e, NETWORK_WINERRORS, NETWORK_ERRNOS)


def run_io_retry(fn: Callable[[Watch], T], *, stall_timeout: float, cancel: threading.Event | None = None,
                 retries: int = 1, delay: float = 1.0) -> T:
    attempt = 0
    while True:
        try:
            return run_io(fn, stall_timeout=stall_timeout, cancel=cancel)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            if attempt >= retries or not is_transient(e):
                raise
            attempt += 1
            end = time.monotonic() + delay
            while time.monotonic() < end:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                time.sleep(0.05)


ERRNO_MESSAGES = {
    "EPERM": "Permission denied (not the owner, or the file is protected)",
    "EACCES": "Permission denied",
    "EROFS": "The share or disk is mounted read-only",
    "EBUSY": "In use by the system (a mount point, or locked by the server)",
    "ENOTEMPTY": "Folder is not empty",
    "ENOSPC": "Not enough space on the disk",
    "EDQUOT": "Disk quota exceeded",
    "EXDEV": "Cannot move across different disks, shares or datasets",
    "ENAMETOOLONG": "Path or file name is too long",
    "ESTALE": "The share was remounted or changed on the server (stale file handle)",
    "ENOTCONN": "Network connection lost (share disconnected)",
    "EIO": "Read/write error (share disconnected, or a failing disk)",
    "EHOSTDOWN": "File server is down",
    "EHOSTUNREACH": "File server unreachable",
    "ENETUNREACH": "Network unreachable",
    "ETIMEDOUT": "Network timeout",
    "ECONNRESET": "Network connection was aborted",
}


def describe_error(e: BaseException) -> str:
    """Short, plain-English description of a filesystem error."""
    if isinstance(e, IOTimeout):
        return f"Timed out: {e}"
    if isinstance(e, ShareDown):
        return f"Share disconnected or unreachable: {e}"
    if isinstance(e, Cancelled):
        return "Cancelled"
    w = getattr(e, "winerror", None)
    messages = {
        2: "File not found (moved or deleted since the scan?)",
        3: "Folder not found (moved or deleted since the scan?)",
        5: "Permission denied",
        19: "The share or disk is read-only",
        32: "File is in use by another program (locked)",
        33: "Part of the file is locked by another program",
        53: "Network path not found (share disconnected?)",
        59: "Unexpected network error",
        64: "Network connection lost (share disconnected)",
        67: "Network name not found (share disconnected?)",
        80: "Destination already exists",
        112: "Not enough space on the disk",
        121: "Network timeout",
        145: "Folder is not empty",
        183: "Destination already exists",
        206: "Path or file name is too long",
        1231: "Network location unreachable",
        1232: "Network location unreachable",
        1236: "Network connection was aborted",
        17: "Cannot move across different drives or shares",
    }
    if w in messages:
        return f"{messages[w]} [WinError {w}]"
    if not paths.WINDOWS and isinstance(e, OSError) and e.errno:
        code = errno.errorcode.get(e.errno, "")
        if code in ERRNO_MESSAGES:
            return f"{ERRNO_MESSAGES[code]} [{code}]"
    if isinstance(e, PermissionError):
        return "Permission denied"
    if isinstance(e, FileNotFoundError):
        return "File not found (moved or deleted since the scan?)"
    if isinstance(e, FileExistsError):
        return "Destination already exists"
    text = str(e) or e.__class__.__name__
    return text


class ShareHealth:
    """Tracks network failures per share; marks a share down after repeated failures.

    Once a share is down, remaining files on it are skipped at once and reported,
    instead of each one waiting for its own timeout.
    """

    def __init__(self, cancel: threading.Event | None = None, probe_timeout: float = 10.0,
                 threshold: int = 3) -> None:
        self.cancel = cancel
        self.probe_timeout = probe_timeout
        self.threshold = threshold
        self._fails: dict[str, int] = defaultdict(int)
        self._down: dict[str, str] = {}
        self._lock = threading.Lock()

    def root(self, p: str) -> str:
        return paths.key(paths.share_root(p))

    def check(self, p: str) -> None:
        r = self.root(p)
        with self._lock:
            reason = self._down.get(r)
        if reason:
            raise ShareDown(f"{paths.share_root(p)} ({reason})")

    def record_ok(self, p: str) -> None:
        r = self.root(p)
        with self._lock:
            self._fails[r] = 0

    def record_failure(self, p: str, e: BaseException) -> None:
        if not is_network_error(e) or isinstance(e, ShareDown):
            return
        r = self.root(p)
        with self._lock:
            self._fails[r] += 1
            count = self._fails[r]
        if count >= self.threshold:
            root = paths.share_root(p)
            try:
                ok = run_io(lambda w: paths.probe_share(root), stall_timeout=self.probe_timeout, cancel=self.cancel)
            except Cancelled:
                return
            except Exception:  # noqa: BLE001
                ok = False
            with self._lock:
                if not ok:
                    self._down[r] = "stopped responding during the scan"
                else:
                    self._fails[r] = 0

    def down_shares(self) -> dict[str, str]:
        with self._lock:
            return dict(self._down)
