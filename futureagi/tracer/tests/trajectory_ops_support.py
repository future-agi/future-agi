"""Shared test doubles for the trajectory operator commands.

- ``FakeRedis``: the subset of redis-py the gate, its legacy seen-key check and
  the canary report use, with HASH values and WRONGTYPE on a string key.
- ``owned_schema_database``: a private ClickHouse database with the v2
  schema applied (optionally without 040), through the same sidecar check as
  conftest's ``_ch_test_apply_v2_schema``.
- ``contract_field``: one collector's field of ``traj:contract:v2`` as
  fi-collector writes it (pkg/trajectory/seen.go SeenContract).
"""

from __future__ import annotations

import fnmatch
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from redis.exceptions import ResponseError

from conftest import (
    _ch_test_http_port,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import apply_schema

SCHEMA_DIR = Path(apply_schema.__file__).parent / "schema"
FILE_040 = "040_trajectory_items.sql"


def ci_requires_clickhouse() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


class FakeRedis:
    """Strings and hashes in one keyspace; a hash read of a string raises
    WRONGTYPE like Redis does."""

    def __init__(self):
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.calls: list[str] = []
        self.closed = False
        # The server clock TIME returns; None follows this process's clock.
        self.clock: float | None = None

    def _all_keys(self) -> list[str]:
        return [*self.strings, *self.hashes]

    def exists(self, *keys):
        self.calls.append("exists")
        return sum(k in self.strings or k in self.hashes for k in keys)

    def get(self, key):
        self.calls.append("get")
        if key in self.hashes:
            raise ResponseError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return self.strings.get(key)

    def set(self, key, value, nx=False, **kwargs):
        self.calls.append("set")
        if nx and (key in self.strings or key in self.hashes):
            return None
        self.hashes.pop(key, None)
        self.strings[key] = value
        return True

    def expire(self, key, seconds):
        return key in self.strings or key in self.hashes

    def delete(self, *keys):
        self.calls.append("delete")
        removed = 0
        for key in keys:
            removed += self.strings.pop(key, None) is not None
            removed += self.hashes.pop(key, None) is not None
        return removed

    def hset(self, key, field, value):
        if key in self.strings:
            raise ResponseError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def hgetall(self, key):
        self.calls.append("hgetall")
        if key in self.strings:
            raise ResponseError(
                "WRONGTYPE Operation against a key holding the wrong kind of value"
            )
        return dict(self.hashes.get(key, {}))

    def scan_iter(self, match="*", count=None):
        return iter([k for k in self._all_keys() if fnmatch.fnmatchcase(k, match)])

    def time(self):
        """Redis TIME: (seconds, microseconds). Not recorded in ``calls``."""
        now = time.time() if self.clock is None else self.clock
        return int(now), int((now % 1) * 1_000_000)

    def close(self):
        self.closed = True


def contract_field(
    writer: str,
    *,
    age_s: int = 60,
    version: int = 2,
    max_reuse_age_s: int = 24 * 3600,
    now_s: float | None = None,
) -> str:
    now = time.time() if now_s is None else now_s
    return json.dumps(
        {
            "v": version,
            "writer": writer,
            "written_at": int(now - age_s),
            "max_reuse_age_s": max_reuse_age_s,
            "key_lifetime_s": 2 * max_reuse_age_s + 3600,
        }
    )


def schema_files(*, with_040: bool) -> list[str]:
    return [
        p.name
        for p in sorted(SCHEMA_DIR.glob("*.sql"))
        if not p.name.startswith("_") and (with_040 or p.name != FILE_040)
    ]


def apply_schema_files(database: str, files: list[str]) -> None:
    """Apply ``files`` to an owned test database (local topology)."""
    _open_ch_test_http_client(database=database).close()
    rc = apply_schema.main(
        [
            "--schema-dir",
            str(SCHEMA_DIR),
            "--ch-host",
            os.environ.get("CH25_HOST", "127.0.0.1"),
            "--ch-http-port",
            str(_ch_test_http_port().port),
            "--ch-user",
            os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME") or "default",
            "--ch-password",
            os.environ.get("CH25_PASSWORD") or os.environ.get("CH_PASSWORD") or "",
            "--ch-database",
            database,
            # Test databases carry the full schema, gated files included.
            apply_schema.ALLOW_GATED_FLAG,
            "--files",
            *files,
        ]
    )
    assert rc == 0, f"schema apply failed with rc={rc}"


@contextmanager
def owned_schema_database(
    prefix: str, *, with_040: bool
) -> Iterator[tuple[str, object, object]]:
    """(database, http client, native client) with the v2 schema applied."""
    try:
        with _ch_test_owned_database(prefix) as database:
            apply_schema_files(database, schema_files(with_040=with_040))
            http = _open_ch_test_http_client(database=database)
            try:
                with _ch_test_native_client(database=database) as native:
                    assert native.execute("SELECT version()")[0][0].startswith("25.3.")
                    yield database, http, native
            finally:
                http.close()
    except pytest.skip.Exception as exc:
        if ci_requires_clickhouse():
            pytest.fail(f"this ClickHouse test must run in CI: {exc}", pytrace=False)
        raise
