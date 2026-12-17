"""xdist worker test DBs cloned from one migrated template database.

The first worker without a test DB migrates its own as usual and copies it to
a template; every other worker clones that template instead of migrating.
"""

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_PREFIX = "_tpl_"


def _migrations_digest() -> str:
    digest = hashlib.sha256()
    for path in sorted(_ROOT.glob("**/migrations/*.py")):
        if ".venv" in path.parts:
            continue
        digest.update(str(path.relative_to(_ROOT)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def template_name(base: str, run_id: str | None) -> str:
    """One template per run with ``run_id``; else one per migrations state."""
    suffix = run_id[:10] if run_id else _migrations_digest()
    return f"{base}{_PREFIX}{suffix}"[:63]


@contextmanager
def _admin_cursor(settings_dict: dict[str, Any]) -> Iterator[Any]:
    import psycopg

    conn = psycopg.connect(
        dbname="postgres",
        user=settings_dict["USER"],
        password=settings_dict["PASSWORD"],
        host=settings_dict["HOST"],
        port=settings_dict["PORT"],
        autocommit=True,
    )
    try:
        yield conn.cursor()
    finally:
        conn.close()


def _exists(cur: Any, name: str) -> bool:
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
    return cur.fetchone() is not None


def exists(settings_dict: dict[str, Any], name: str) -> bool:
    with _admin_cursor(settings_dict) as cur:
        return _exists(cur, name)


def clone_or_build(
    settings_dict: dict[str, Any],
    worker_db: str,
    template: str,
    build_worker_db: Callable[[], None],
) -> bool:
    """Clone ``worker_db`` from ``template`` (True), or build both (False)."""
    from django.db import connections

    base = template[: template.index(_PREFIX)]
    lock_key = int(hashlib.sha256(base.encode()).hexdigest()[:15], 16)
    with _admin_cursor(settings_dict) as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        try:
            if not _exists(cur, template):
                build_worker_db()
                connections.close_all()
                # Templates of older migration states only take disk space.
                cur.execute(
                    "SELECT datname FROM pg_database WHERE datname LIKE %s",
                    (f"{base}{_PREFIX}%",),
                )
                for (stale,) in cur.fetchall():
                    cur.execute(f'DROP DATABASE IF EXISTS "{stale}" WITH (FORCE)')
                cur.execute(f'CREATE DATABASE "{template}" TEMPLATE "{worker_db}"')
                return False
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
        cur.execute(f'DROP DATABASE IF EXISTS "{worker_db}" WITH (FORCE)')
        cur.execute(f'CREATE DATABASE "{worker_db}" TEMPLATE "{template}"')
        return True


def drop(settings_dict: dict[str, Any], template: str) -> None:
    with _admin_cursor(settings_dict) as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{template}" WITH (FORCE)')
