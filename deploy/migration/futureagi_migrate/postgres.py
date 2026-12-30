"""PostgreSQL and ``trajectdb pg-mirror``, as subprocesses.

The connection comes from the environment (``TRAJECTDB_PG_DSN``) and stays
there: an argument is visible to every user of the host.
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .commands import BASELINE_VERSION, pg_mirror_command
from .routing import PG_TABLES


class PostgresError(RuntimeError):
    """PostgreSQL or its mirror is not in the state a phase needs."""


def libpq_environment(dsn: str) -> dict[str, str]:
    """The variables libpq reads instead of an argument with a password."""
    parts = urllib.parse.urlsplit(dsn)
    if parts.scheme not in {"postgres", "postgresql"} or not parts.hostname:
        raise ValueError("TRAJECTDB_PG_DSN must be a postgresql:// URL")
    found = {
        "PGHOST": parts.hostname, "PGPORT": str(parts.port or 5432),
        "PGDATABASE": urllib.parse.unquote(parts.path.lstrip("/")),
        "PGUSER": urllib.parse.unquote(parts.username or ""), "PGPASSWORD": urllib.parse.unquote(parts.password or ""),
        "PGCONNECT_TIMEOUT": "10",
    }
    for key, value in urllib.parse.parse_qsl(parts.query):
        if key in ("sslmode", "sslrootcert", "sslcert", "sslkey"):
            found["PG" + key.upper()] = value
    return {key: value for key, value in found.items() if value}


@dataclass(frozen=True)
class Mirror:
    dsn: str = field(repr=False)
    target_url: str
    api_key: str = field(default="", repr=False)
    checkpoint: str = "pg_mirror.pgcd"
    slot: str = "futureagi_pg_mirror"
    publication: str = "futureagi_publication"
    binary: str = "trajectdb"
    psql: str = "psql"
    version: str = BASELINE_VERSION
    status_url: str = ""
    tables: tuple[str, ...] = PG_TABLES
    extra: tuple[str, ...] = ()

    def query(self, sql: str) -> list[list[str]]:
        try:
            done = subprocess.run(
                [self.psql, "-X", "-A", "-t", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-c", sql],
                env={"PATH": os.environ.get("PATH", ""), **libpq_environment(self.dsn)},
                capture_output=True, text=True, timeout=60,
            )
        except FileNotFoundError:
            raise PostgresError("psql is not installed, so PostgreSQL cannot be checked") from None
        except subprocess.TimeoutExpired:
            raise PostgresError("PostgreSQL did not answer in 60 seconds") from None
        if done.returncode:
            raise PostgresError(f"PostgreSQL refused the check: {(done.stderr.strip().splitlines() or ['no reason given'])[0][:200]}")
        return [line.split("\t") for line in done.stdout.splitlines() if line]

    def check(self) -> dict[str, Any]:
        """What the mirror needs of PostgreSQL. Reads only."""
        [[level]] = self.query("SHOW wal_level")
        names = ", ".join(f"('{name}')" for name in self.tables)
        unkeyed = [row[0] for row in self.query(
            f"SELECT t.name FROM (VALUES {names}) AS t(name) WHERE NOT EXISTS (SELECT 1 FROM pg_index i"
            " WHERE i.indrelid = to_regclass('public.' || quote_ident(t.name)) AND i.indisprimary)"
        )]
        return {"wal_level": level, "tables_missing_or_without_primary_key": unkeyed}

    def _command(self) -> list[str]:
        command = pg_mirror_command(
            target_url=self.target_url, slot=self.slot, publication=self.publication, tables=self.tables,
            checkpoint=self.checkpoint, version=self.version, binary=self.binary,
        )
        return [*command, *self.extra]

    def _environment(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("TRAJECTDB_PG_")}
        env["TRAJECTDB_PG_DSN"] = self.dsn
        if self.api_key:
            env["TRAJECTDB_API_KEY"] = self.api_key
        return env

    def parity(self) -> tuple[bool, dict[str, Any]]:
        """V6: a digest of every mirrored row, computed by the mirror itself."""
        try:
            done = subprocess.run(
                [*self._command(), "--verify-parity-deep"], env=self._environment(), capture_output=True, text=True, timeout=6 * 3600
            )
        except FileNotFoundError:
            raise PostgresError(f"{self.binary} is not installed") from None
        lines = [line for line in (done.stdout + "\n" + done.stderr).splitlines() if line.strip()]
        details = {"exit_code": done.returncode, "tables": len(self.tables), "last_lines": [line[:300] for line in lines[-5:]]}
        return done.returncode == 0, details

    def bootstrap(self, *, max_lag_ms: int, timeout: float, report: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Wait until the mirror has copied every table and follows the changes.

        A mirror service that already runs is only waited for (``status_url``).
        Without one it is started here with the service's checkpoint file, and
        stopped again once it has caught up, for the service to go on from.
        """
        if self.status_url:
            return self._wait(self.status_url, None, max_lag_ms, timeout, report)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        pathlib.Path(self.checkpoint).parent.mkdir(parents=True, exist_ok=True)
        log = pathlib.Path(self.checkpoint).with_suffix(".log")
        with log.open("ab") as output:
            os.chmod(log, 0o600)
            try:
                process = subprocess.Popen(
                    [*self._command(), "--auto-create-publication", "--metrics-bind", f"127.0.0.1:{port}"],
                    env=self._environment(), stdout=output, stderr=output,
                )
            except FileNotFoundError:
                raise PostgresError(f"{self.binary} is not installed") from None
            try:
                state = self._wait(f"http://127.0.0.1:{port}", process, max_lag_ms, timeout, report)
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                    try:
                        process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
        return {**state, "checkpoint": self.checkpoint, "log": str(log)}

    def _wait(self, url: str, process: Any, max_lag_ms: int, timeout: float, report: Callable) -> dict[str, Any]:
        url, deadline, state = url.removesuffix("/status").rstrip("/"), time.monotonic() + timeout, {}
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                raise PostgresError(f"pg-mirror ended with code {process.returncode}; see its log beside the checkpoint")
            state = _status(url)
            if state.get("ready") and state["lag_ms"] is not None and state["lag_ms"] <= max_lag_ms:
                report({"mirror": state})
                return state
            time.sleep(0.5)
        raise PostgresError(f"the mirror was not ready within {timeout:.0f} seconds: {state or 'no answer'}")


def _status(url: str) -> dict[str, Any]:
    def get(path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(url + path, timeout=5) as response:
                return response.status, response.read(100_000)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(100_000)

    try:
        ready, _ = get("/readyz")
        code, body = get("/status")
        status: Mapping[str, Any] = json.loads(body) if code == 200 else {}
    except (OSError, ValueError):
        return {}
    lag = status.get("replication_lag_ms")
    return {"ready": ready == 200, "lag_ms": None if lag is None else int(lag), "snapshot_complete": status.get("snapshot_complete")}


__all__ = ["Mirror", "PostgresError", "libpq_environment"]
