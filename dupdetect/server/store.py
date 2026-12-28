"""What the server keeps in its config folder.

config.json   settings, login and API keys (readable by the app's user only)
index.sqlite  the library index: every folder and file as last listed, plus jobs and sessions
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import sqlite3
import threading
import time
from typing import Callable

from ..engine import paths
from ..engine.walker import DirListing, FileEntry

DEFAULTS = {
    "version": 1,
    "auth": {"username": "", "password": "", "api_key": ""},
    "schedule": {"interval_min": 60, "settle_min": 10},
    "engine": {},                                               # changed engine Settings
    "connections": [],      # [{"id", "type", "name", "url", "api_key", "enabled", "mappings": [{"remote", "local"}]}]
    "hidden": [],                                               # ids of groups the user doesn't want to see
}


class Config:
    """config.json. ``data`` is replaced on every change, never modified, so readers need no lock."""

    def __init__(self, folder: str) -> None:
        self.path = os.path.join(folder, "config.json")
        self._lock = threading.Lock()
        self.data = self._load()
        if not self.data["auth"]["api_key"]:
            self.update(lambda d: d["auth"].update(api_key=secrets.token_hex(16)))

    def _load(self) -> dict:
        data = copy.deepcopy(DEFAULTS)
        try:
            with open(self.path, encoding="utf-8") as f:
                stored = json.load(f)
            if not isinstance(stored, dict):
                raise ValueError("not a settings file")
        except FileNotFoundError:
            return data
        except ValueError as e:
            # Starting with defaults would remove the login and let anyone set a new one.
            raise SystemExit(f"{self.path} is damaged ({e}). Restore it from a backup, or delete it to start over.")
        for k, v in stored.items():
            if isinstance(data.get(k), dict) and isinstance(v, dict):
                data[k].update(v)
            else:
                data[k] = v
        return data

    def update(self, change: Callable[[dict], None]) -> None:
        with self._lock:
            d = copy.deepcopy(self.data)
            change(d)
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.data = d


SCHEMA = """
CREATE TABLE IF NOT EXISTS dirs (id INTEGER PRIMARY KEY, path BLOB NOT NULL, root BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS files (dir INTEGER NOT NULL, name BLOB NOT NULL, size INTEGER NOT NULL,
    mtime INTEGER NOT NULL, dev INTEGER NOT NULL, ino INTEGER NOT NULL, since REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, kind TEXT, title TEXT, state TEXT, message TEXT,
    started REAL, finished REAL);
CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, expires REAL NOT NULL);
"""


def _to_db(n: int) -> int:          # SQLite integers are signed, inode numbers are not
    return n - (1 << 64) if n >= 1 << 63 else n


def _from_db(n: int) -> int:
    return n + (1 << 64) if n < 0 else n


class Index:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        try:
            self._db = self._open()
        except sqlite3.OperationalError:
            raise                               # locked or not writable: not a reason to throw it away
        except sqlite3.DatabaseError:
            os.replace(path, f"{path}.corrupt-{int(time.time())}")      # it is rebuilt by the next check
            self._db = self._open()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(SCHEMA)
        db.execute("SELECT count(*) FROM files").fetchone()
        return db

    # --- the listing ---------------------------------------------------------------
    def load(self) -> dict[str, DirListing]:
        with self._lock:
            by_id = {i: DirListing(os.fsdecode(p), os.fsdecode(r))
                     for i, p, r in self._db.execute("SELECT id, path, root FROM dirs")}
            for i, name, size, mtime, dev, ino, since in self._db.execute("SELECT * FROM files"):
                d, n = by_id[i], os.fsdecode(name)
                d.files.append(FileEntry(paths.join(d.path, n), n, size, mtime, _from_db(dev), _from_db(ino), since))
        dirs = {paths.key(d.path): d for d in by_id.values()}
        for d in by_id.values():
            up = dirs.get(paths.key(paths.parent(d.path)))
            if up is not None and up is not d:
                up.subdirs.append(d.path)
        return dirs

    def save(self, dirs: dict[str, DirListing]) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM files")
            self._db.execute("DELETE FROM dirs")
            self._db.executemany("INSERT INTO dirs VALUES (?,?,?)", (
                (i, os.fsencode(d.path), os.fsencode(d.root)) for i, d in enumerate(dirs.values())))
            self._db.executemany("INSERT INTO files VALUES (?,?,?,?,?,?,?)", (
                (i, os.fsencode(f.name), f.size, f.mtime_ns, _to_db(f.dev), _to_db(f.ino), f.since)
                for i, d in enumerate(dirs.values()) for f in d.files))

    # --- small values ------------------------------------------------------------------
    def meta(self, k: str, default=None):
        with self._lock:
            row = self._db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, k: str, v) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, json.dumps(v)))

    # --- finished jobs -----------------------------------------------------------------
    def add_job(self, kind: str, title: str, state: str, message: str, started: float, finished: float) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO jobs(kind, title, state, message, started, finished) VALUES (?,?,?,?,?,?)",
                             (kind, title, state, message, started, finished))
            self._db.execute("DELETE FROM jobs WHERE id <= (SELECT max(id) FROM jobs) - 200")

    def jobs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT kind, title, state, message, started, finished FROM jobs "
                                    "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(zip(("kind", "title", "state", "message", "started", "finished"), r)) for r in rows]

    # --- logins ----------------------------------------------------------------------------
    def add_session(self, digest: str, expires: float) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            self._db.execute("INSERT INTO sessions VALUES (?,?)", (digest, expires))

    def has_session(self, digest: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM sessions WHERE hash=? AND expires > ?",
                                    (digest, time.time())).fetchone() is not None

    def drop_session(self, digest: str | None = None) -> None:
        """Log one browser out, or all of them."""
        with self._lock, self._db:
            if digest is None:
                self._db.execute("DELETE FROM sessions")
            else:
                self._db.execute("DELETE FROM sessions WHERE hash=?", (digest,))

    def close(self) -> None:
        with self._lock:
            self._db.close()
