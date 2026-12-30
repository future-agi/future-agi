"""Durable migration state and process safety primitives."""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import socket
import sqlite3
import time
from dataclasses import dataclass

EXIT_PASS = 0
EXIT_ERROR = 1
EXIT_DRIFT = 2
EXIT_PREFLIGHT_FAIL = 3
EXIT_LOCKED = 4


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


class LockHeld(RuntimeError):
    pass


@dataclass
class MigrationLock:
    path: pathlib.Path
    fd: int | None = None

    def acquire(self, *, phase: str = "", break_lock: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"host": socket.gethostname(), "pid": os.getpid(), "started_at": utc_now(), "phase": phase, "container_label": os.environ.get("MIGRATION_CONTAINER_LABEL", "ai.futureagi.tdb-migration.project=unknown")}
        try:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if not break_lock:
                raise LockHeld(f"migration lock exists: {self.path}")
            # Breaking is explicit. A stale lock is safe to replace, while a live
            # owner is never silently displaced.
            try:
                old = json.loads(self.path.read_text())
                pid = int(old.get("pid", 0))
                os.kill(pid, 0)
            except (FileNotFoundError, json.JSONDecodeError, ValueError, ProcessLookupError, PermissionError):
                self.path.unlink(missing_ok=True)
                self.acquire(phase=phase, break_lock=False)
                return
            raise LockHeld(f"cannot break active migration lock owned by pid {pid}")
        os.write(self.fd, (json.dumps(payload, sort_keys=True) + "\n").encode())
        os.fsync(self.fd)

    def release(self) -> None:
        # Only the process that successfully created the O_EXCL file may remove it.
        # This preserves an active owner lock when a second invocation returns 4.
        if self.fd is None:
            return
        os.close(self.fd)
        self.fd = None
        self.path.unlink(missing_ok=True)

    def __enter__(self) -> "MigrationLock":
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def require_private_file(path: str | os.PathLike[str]) -> pathlib.Path:
    """Validate a credential/config file and reject symlinks and permissive modes."""
    p = pathlib.Path(path)
    st = p.lstat()
    if not p.is_file() or p.is_symlink():
        raise ValueError(f"credential file must be a regular file: {p}")
    if st.st_mode & 0o077:
        raise ValueError(f"credential file must be mode 0600: {p}")
    return p


class StateJournal:
    """SQLite WAL journal with phase, watermark, and receipt records."""
    def __init__(self, path: str | os.PathLike[str]):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=5000")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS migration_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, phase TEXT NOT NULL, event TEXT NOT NULL,
          payload TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS watermarks(
          name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS receipts(
          name TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL
        );
        """)
        self.db.commit()

    def event(self, phase: str, event: str, payload: object | None = None) -> None:
        self.db.execute("INSERT INTO migration_events(phase,event,payload,created_at) VALUES(?,?,?,?)", (phase, event, json.dumps(payload or {}, sort_keys=True, default=str), utc_now()))
        self.db.commit()

    def set_watermark(self, name: str, value: object) -> None:
        self.db.execute("INSERT INTO watermarks(name,value,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (name, json.dumps(value, sort_keys=True, default=str), utc_now()))
        self.db.commit()

    def get_watermark(self, name: str, default: object = None) -> object:
        row = self.db.execute("SELECT value FROM watermarks WHERE name=?", (name,)).fetchone()
        return default if row is None else json.loads(row[0])

    def watermarks(self, prefix: str) -> list[tuple[str, object]]:
        """Those whose name starts with ``prefix``, without it."""
        rows = self.db.execute("SELECT name, value FROM watermarks WHERE substr(name, 1, ?) = ?", (len(prefix), prefix)).fetchall()
        return [(name[len(prefix):], json.loads(value)) for name, value in rows]

    def receipt(self, name: str, payload: object) -> None:
        self.db.execute("INSERT INTO receipts(name,payload,created_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET payload=excluded.payload,created_at=excluded.created_at", (name, json.dumps(payload, sort_keys=True, default=str), utc_now()))
        self.db.commit()

    def close(self) -> None:
        self.db.close()
