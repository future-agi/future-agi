"""Durable migration state and process safety primitives."""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import pathlib
import socket
import sqlite3
import threading
from collections.abc import Iterable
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


# Lock files this very process holds. In a container the next run often has the
# same process id as the one that was killed, so the id alone does not say it.
_OURS: set[str] = set()


@dataclass
class MigrationLock:
    path: pathlib.Path
    fd: int | None = None
    # The owner of a dead run's lock that this one replaced.
    replaced: dict | None = None

    def owner(self) -> dict | None:
        """Who holds the lock, with ``state``: ``running``, ``dead`` (this host
        has no such process any more) or ``unknown`` (another host, or a file
        that does not say). ``None`` without a lock."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return None
        try:
            found = json.loads(text)
            pid, host = int(found["pid"]), str(found["host"])
        except (ValueError, KeyError, TypeError):
            return {"state": "unknown"}
        found = {name: found.get(name) for name in ("pid", "host", "phase", "started_at")}
        if host != socket.gethostname() or pid <= 0:
            return {**found, "state": "unknown"}
        if pid == os.getpid():
            return {**found, "state": "running" if str(self.path.absolute()) in _OURS else "dead"}
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return {**found, "state": "dead"}
        except PermissionError:
            pass  # It is there, and another user's.
        return {**found, "state": "running"}

    def acquire(self, *, phase: str = "", break_lock: bool = False) -> None:
        """Take the lock. That of a process of this host which is gone is
        replaced; one that nobody can judge only with ``break_lock``; one of a
        running process never."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._create(phase):
            return
        # One at a time: of two runs that find the same dead lock, the second
        # must see the first one's new lock and not remove that.
        with self.path.with_name(self.path.name + ".takeover").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            owner = self.owner()
            if owner is not None:
                if owner["state"] == "running":
                    raise LockHeld(f"migration lock {self.path}: `{owner['phase']}` runs as pid {owner['pid']} since {owner['started_at']}")
                if owner["state"] == "unknown" and not break_lock:
                    raise LockHeld(
                        f"migration lock exists: {self.path} (host {owner.get('host') or 'not named'}, pid {owner.get('pid') or 'not named'})."
                        " This host cannot tell whether that run still works; --break-lock if you know that it does not"
                    )
                self.path.unlink(missing_ok=True)
            if not self._create(phase):
                raise LockHeld(f"another run took the migration lock {self.path} just now")
            self.replaced = owner

    def _create(self, phase: str) -> bool:
        payload = {"host": socket.gethostname(), "pid": os.getpid(), "started_at": utc_now(), "phase": phase, "container_label": os.environ.get("MIGRATION_CONTAINER_LABEL", "ai.futureagi.tdb-migration.project=unknown")}
        try:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        _OURS.add(str(self.path.absolute()))
        os.write(self.fd, (json.dumps(payload, sort_keys=True) + "\n").encode())
        os.fsync(self.fd)
        return True

    def release(self) -> None:
        # Only the process that successfully created the O_EXCL file may remove it.
        # This preserves an active owner lock when a second invocation returns 4.
        if self.fd is None:
            return
        try:
            mine, there = os.fstat(self.fd), self.path.stat()
            if (mine.st_dev, mine.st_ino) == (there.st_dev, there.st_ino):  # Not one that broke this.
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        os.close(self.fd)
        self.fd = None
        _OURS.discard(str(self.path.absolute()))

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
    """SQLite WAL journal with phase, watermark, receipt and quarantine records.

    The workers of a copy share one: each call holds ``lock`` for its statement
    and its commit. ``read_only`` is for looking at it while another run works."""
    def __init__(self, path: str | os.PathLike[str], *, read_only: bool = False):
        self.path = pathlib.Path(path)
        self.lock = threading.RLock()
        if read_only:
            self.db = sqlite3.connect(self.path if self.path.exists() else ":memory:")
            self.db.execute("PRAGMA busy_timeout=5000")
            if self.path.exists():
                self.db.execute("PRAGMA query_only=ON")
            else:
                self._create_tables()
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=5000")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._create_tables()

    def _create_tables(self) -> None:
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
        CREATE TABLE IF NOT EXISTS quarantine(
          source TEXT NOT NULL, identity TEXT NOT NULL, scope TEXT NOT NULL, row TEXT NOT NULL,
          reason TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(source, identity)
        );
        """)
        self.db.commit()

    def write(self, sql: str, values: tuple = ()) -> None:
        with self.lock:
            self.db.execute(sql, values)
            self.db.commit()

    def read(self, sql: str, values: tuple = ()) -> list[tuple]:
        with self.lock:
            return self.db.execute(sql, values).fetchall()

    def event(self, phase: str, event: str, payload: object | None = None) -> None:
        self.write("INSERT INTO migration_events(phase,event,payload,created_at) VALUES(?,?,?,?)", (phase, event, json.dumps(payload or {}, sort_keys=True, default=str), utc_now()))

    def set_watermark(self, name: str, value: object) -> None:
        self.write("INSERT INTO watermarks(name,value,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (name, json.dumps(value, sort_keys=True, default=str), utc_now()))

    def set_watermarks(self, items: Iterable[tuple[str, object]]) -> None:
        now = utc_now()
        rows = [(name, json.dumps(value, sort_keys=True, default=str), now) for name, value in items]
        if not rows:
            return
        with self.lock:
            self.db.executemany(
                "INSERT INTO watermarks(name,value,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                rows,
            )
            self.db.commit()

    def get_watermark(self, name: str, default: object = None) -> object:
        rows = self.read("SELECT value FROM watermarks WHERE name=?", (name,))
        return json.loads(rows[0][0]) if rows else default

    def watermarks(self, prefix: str) -> list[tuple[str, object]]:
        """Those whose name starts with ``prefix``, without it."""
        rows = self.read("SELECT name, value FROM watermarks WHERE substr(name, 1, ?) = ?", (len(prefix), prefix))
        return [(name[len(prefix):], json.loads(value)) for name, value in rows]

    def receipt(self, name: str, payload: object) -> None:
        self.write("INSERT INTO receipts(name,payload,created_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET payload=excluded.payload,created_at=excluded.created_at", (name, json.dumps(payload, sort_keys=True, default=str), utc_now()))

    def close(self) -> None:
        self.db.close()
