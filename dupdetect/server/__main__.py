"""Entry point of the container: python -m dupdetect.server

Environment:
  SCAN_FOLDERS        folders to look in, separated by commas (paths inside the container)
  PROTECTED_FOLDERS   compared with the others, but nothing is ever removed from these
  CONFIG_DIR (/config), PORT (8585), PUID, PGID, UMASK, TZ, LOG_LEVEL
  TRUSTED_PROXY       address of a reverse proxy that may tell who the visitor is (X-Forwarded-For)
"""
from __future__ import annotations

import fcntl
import logging
import logging.handlers
import os
import re
import signal
import sys
import time

STOP_WAIT = 50      # seconds; stop_grace_period in the compose file has to be longer


def number(name: str, default: int, base: int = 10) -> int:
    try:
        return int(os.environ.get(name) or str(default), base)
    except ValueError:
        sys.exit(f"{name} should be a number, not {os.environ[name]!r}")


def drop_root(folder: str) -> None:
    """Started as root (the default): hand the config folder to PUID:PGID and become that user."""
    os.umask(number("UMASK", 0o022, 8) if os.environ.get("UMASK") else 0o022)
    if os.getuid() != 0:
        return
    uid, gid = number("PUID", 1000), number("PGID", 1000)
    os.makedirs(folder, exist_ok=True)
    for top, dirs, files in os.walk(folder):
        for p in [top, *(os.path.join(top, n) for n in dirs + files)]:
            st = os.lstat(p)
            if (st.st_uid, st.st_gid) != (uid, gid):
                os.lchown(p, uid, gid)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["HOME"] = folder


class OneLine(logging.Formatter):
    """File names and requests can hold line breaks and terminal codes. Those can't add lines or hide any."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        record.message = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", lambda m: repr(m[0])[1:-1], record.message)
        return super().formatMessage(record)


def set_up_logging(folder: str) -> None:
    os.makedirs(os.path.join(folder, "logs"), exist_ok=True)
    out = logging.StreamHandler(sys.stdout)
    file = logging.handlers.RotatingFileHandler(os.path.join(folder, "logs", "app.log"), maxBytes=2_000_000,
                                                backupCount=3, encoding="utf-8", errors="backslashreplace")
    level = (os.environ.get("LOG_LEVEL") or "INFO").strip().upper()
    known = level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
    for x in (out, file):
        x.setFormatter(OneLine("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=level if known else "INFO", handlers=[out, file])
    if not known:
        logging.getLogger("dupdetect").warning("LOG_LEVEL should be DEBUG, INFO, WARNING or ERROR, not %r. Using INFO", level)
    logging.getLogger("waitress.queue").setLevel(logging.ERROR)


def only_one(folder: str):
    """Two apps on one config folder would damage it. During an update the old one may still be stopping."""
    f = open(os.path.join(folder, ".lock"), "w")
    end = time.monotonic() + STOP_WAIT + 15
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.monotonic() > end:
                sys.exit(f"Another copy of the app is already using {folder}")
            time.sleep(0.5)


def main() -> None:
    folder = os.path.abspath(os.environ.get("CONFIG_DIR") or "/config")
    os.environ["DUPDETECT_DATA_DIR"] = folder
    drop_root(folder)
    if not os.access(folder, os.W_OK | os.X_OK):
        sys.exit(f"{folder} is not writable for user {os.getuid()}:{os.getgid()}")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))       # process 1 gets no default handler
    set_up_logging(folder)
    log = logging.getLogger("dupdetect")
    lock = only_one(folder)

    import waitress

    from .. import __version__
    from .jobs import Runner
    from .library import Library, parse_folders
    from .store import Config
    from .web import create_app

    try:
        scan, protected = parse_folders(os.environ.get("SCAN_FOLDERS", ""), os.environ.get("PROTECTED_FOLDERS", ""),
                                        folder)
    except ValueError as e:
        sys.exit(str(e))
    cfg = Config(folder)
    lib = Library(cfg, folder, scan, protected)
    def due() -> float | None:
        return lib.next_check if lib.scan else None
    runner = Runner(lib.index, due, lambda: runner.submit("check", "Library check", lib.check, once=True))
    port, proxy = number("PORT", 8585), (os.environ.get("TRUSTED_PROXY") or "").strip()
    trust = {"trusted_proxy": proxy, "trusted_proxy_count": 1, "trusted_proxy_headers": {"x-forwarded-for"}} if proxy else {}
    server = waitress.create_server(create_app(cfg, lib, runner), host="0.0.0.0", port=port, threads=8,
                                    ident=None, clear_untrusted_proxy_headers=False, **trust,
                                    max_request_body_size=4 * 1024 * 1024)      # stored before anyone is logged in
    runner.submit("startup", "Start", lib.startup)
    runner.start()
    log.info("DuplicateDectarr %s is listening on port %d as user %d:%d", __version__, port, os.getuid(),
             os.getgid())
    if scan:
        log.info("Scanning %s", ", ".join(p + (" (protected)" if p in protected else "") for p in scan))
    else:
        log.warning("SCAN_FOLDERS is not set, so there is nothing to scan")
    try:
        server.run()
    except SystemExit:
        pass
    log.info("Stopping. A move that is under way is finished first")
    if runner.stop(STOP_WAIT):
        lib.close()
        log.info("Stopped")
    else:
        log.warning("The current file did not finish in time. The next start finds out what happened to it")
    logging.shutdown()
    lock.close()
    os._exit(0)         # calls that hang on a dead share would keep the process alive


if __name__ == "__main__":
    main()
