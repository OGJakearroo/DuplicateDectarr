"""SQLite cache of scan results, kept in the app data folder (never on a share).

Media info and hashes are valid while path + size + mtime are unchanged.
Parsed names depend only on the path (and the parser version).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from . import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    key TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    media TEXT,
    phash TEXT,
    phash_chunk INTEGER,
    fhash TEXT,
    seen REAL
);
CREATE TABLE IF NOT EXISTS names (
    key TEXT PRIMARY KEY,
    ver INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nfo (
    key TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def _key(path: str) -> str:
    """Path key as valid text. Linux file names can hold bytes that aren't UTF-8; SQLite refuses those."""
    k = paths.key(path)
    try:
        k.encode("utf-8")
        return k
    except UnicodeEncodeError:
        return "bytes:" + os.fsencode(k).hex()


class Cache:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._pending = 0
        self.hits = 0
        self.misses = 0
        try:
            self._conn = self._open()
        except sqlite3.OperationalError:
            raise           # locked, or the folder isn't writable: moving a live database aside would break it
        except sqlite3.DatabaseError:
            # Corrupt cache: keep a copy aside and start fresh. It is only a cache.
            try:
                os.replace(db_path, db_path + f".corrupt-{int(time.time())}")
            except OSError:
                pass
            self._conn = self._open()

    def _open(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        conn.execute("SELECT count(*) FROM files").fetchone()
        return conn

    # --- names -------------------------------------------------------------
    def get_name(self, path: str, ver: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT ver, data FROM names WHERE key=?", (_key(path),)).fetchone()
        if row and row[0] == ver:
            return json.loads(row[1])
        return None

    def put_name(self, path: str, ver: int, data: dict) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO names(key, ver, data) VALUES (?,?,?)",
                               (_key(path), ver, json.dumps(data)))
            self._tick()

    # --- files -------------------------------------------------------------
    def get_file(self, path: str, size: int, mtime: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT size, mtime, media, phash, phash_chunk, fhash FROM files WHERE key=?",
                (_key(path),)).fetchone()
        if not row or row[0] != size or row[1] != mtime:
            return None
        return {"media": json.loads(row[2]) if row[2] else None, "phash": row[3], "phash_chunk": row[4],
                "fhash": row[5]}

    def _upsert(self, path: str, size: int, mtime: int, column: str, value, extra: dict | None = None) -> None:
        k = _key(path)
        with self._lock:
            row = self._conn.execute("SELECT size, mtime FROM files WHERE key=?", (k,)).fetchone()
            if row is None or row[0] != size or row[1] != mtime:
                self._conn.execute(
                    "INSERT OR REPLACE INTO files(key, size, mtime, media, phash, phash_chunk, fhash, seen) "
                    "VALUES (?,?,?,NULL,NULL,NULL,NULL,?)", (k, size, mtime, time.time()))
            sets = {column: value, **(extra or {})}
            assign = ", ".join(f"{c}=?" for c in sets)
            self._conn.execute(f"UPDATE files SET {assign}, seen=? WHERE key=?", (*sets.values(), time.time(), k))
            self._tick()

    def put_media(self, path: str, size: int, mtime: int, media: dict) -> None:
        self._upsert(path, size, mtime, "media", json.dumps(media))

    def put_phash(self, path: str, size: int, mtime: int, phash: str, chunk: int) -> None:
        self._upsert(path, size, mtime, "phash", phash, {"phash_chunk": chunk})

    def put_fhash(self, path: str, size: int, mtime: int, fhash: str) -> None:
        self._upsert(path, size, mtime, "fhash", fhash)

    # --- nfo -------------------------------------------------------------
    def get_nfo(self, path: str, size: int, mtime: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT size, mtime, data FROM nfo WHERE key=?", (_key(path),)).fetchone()
        if row and row[0] == size and row[1] == mtime:
            return json.loads(row[2])
        return None

    def put_nfo(self, path: str, size: int, mtime: int, data: dict) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO nfo(key, size, mtime, data) VALUES (?,?,?,?)",
                               (_key(path), size, mtime, json.dumps(data)))
            self._tick()

    # --- housekeeping ----------------------------------------------------
    def _tick(self) -> None:
        self._pending += 1
        if self._pending >= 200:
            self._conn.commit()
            self._pending = 0

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()
            self._pending = 0

    def clear(self) -> None:
        with self._lock:
            for t in ("files", "names", "nfo"):
                self._conn.execute(f"DELETE FROM {t}")
            self._conn.commit()
        with self._lock:
            self._conn.execute("VACUUM")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except sqlite3.Error:
                pass
