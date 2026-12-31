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
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .adapters import AdapterError, TrajectDBTarget
from .commands import BASELINE_VERSION, pg_mirror_command
from .mirror_rows import compare_table, differs_in_key_type_only
from .routing import PG_TABLES

# The largest table the mirror's own check gets. Measured on 1.14.2, one page of
# 2,000 rows costs it 0.7 s at 150,000 rows and 9.4 s at 500,000.
MIRROR_CHECK_ROWS = 50_000
# How much of PostgreSQL's log may wait when `populate` calls the mirror ready.
MAX_WAL_LAG_BYTES = 1024 * 1024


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
    workers: int = 1
    check_timeout: float = 3600

    def __post_init__(self) -> None:
        if any(option.split("=")[0] == "--heal-drift" for option in self.extra):
            raise ValueError(
                "--heal-drift is not for a migration: where only the type of a key differs (usage_apicalllog.id in an older"
                " store) it would act on every row. `populate` copies the tables again from PostgreSQL"
            )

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

    def _command(self, tables: Iterable[str] = ()) -> list[str]:
        command = pg_mirror_command(
            target_url=self.target_url, slot=self.slot, publication=self.publication, tables=tuple(tables) or self.tables,
            checkpoint=self.checkpoint, version=self.version, binary=self.binary,
        )
        return [*command, *self.extra]

    def _environment(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("TRAJECTDB_PG_")}
        env["TRAJECTDB_PG_DSN"] = self.dsn
        if self.api_key:
            env["TRAJECTDB_API_KEY"] = self.api_key
        return env

    def _copy_out(self, sql: str) -> Iterator[dict[str, Any]]:
        """The rows of a query, streamed: psql would hold a plain one in memory."""
        environment = {"PATH": os.environ.get("PATH", ""), "PGTZ": "UTC", "PGDATESTYLE": "ISO", **libpq_environment(self.dsn)}
        with tempfile.TemporaryFile() as said:
            process = subprocess.Popen(
                [self.psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-c", f"COPY (SELECT row_to_json(r) FROM ({sql}) AS r) TO STDOUT"],
                env=environment, stdout=subprocess.PIPE, stderr=said,
            )
            try:
                for line in process.stdout:
                    # COPY doubles each backslash; JSON has no other character COPY changes.
                    yield json.loads(line.replace(b"\\\\", b"\\"))
                if process.wait():
                    said.seek(0)
                    raise PostgresError(f"PostgreSQL broke off a read: {said.read(300).decode('utf-8', 'replace').strip()}")
            finally:
                if process.poll() is None:
                    process.kill()
                process.stdout.close()
                process.wait()

    def _by_content(self, table: str, target: TrajectDBTarget) -> dict[str, Any]:
        relation = f"'public.{table}'::regclass"
        columns = [row[0] for row in self.query(f"SELECT attname FROM pg_attribute WHERE attrelid = {relation} AND attnum > 0 AND NOT attisdropped ORDER BY attnum")]
        key = [row[0] for row in self.query(
            f"SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey) WHERE i.indrelid = {relation} AND i.indisprimary"
        )]
        if len(key) != 1:
            raise PostgresError(f"the key of {table} has {len(key)} columns, and only one can be read in order")
        return compare_table(self._copy_out, columns, key[0], table, target, workers=self.workers)

    def compact(self, target: TrajectDBTarget) -> dict[str, int]:
        """Join the versions of each mirrored row into one, and say how many
        rows are left. Each change is a row of its own until then, and a read of
        a table with a long history holds all of them. Rows deleted in
        PostgreSQL keep their mark, so that a running mirror can go on."""
        left = {}
        for table in self.tables:
            answer = target.optimize(f"pg_{table}").split()  # name, OPTIMIZED, rows before, rows after
            numbers = [int(word) for word in answer[answer.index("OPTIMIZED") + 1:] if word.isdigit()]
            left[table] = numbers[1] if len(numbers) > 1 else MIRROR_CHECK_ROWS + 1
        return left

    def _expected_rows(self) -> dict[str, int]:
        """PostgreSQL's own estimate; a table it never looked at has none."""
        names = ", ".join(f"'{name}'" for name in self.tables)
        return {name: int(n) for name, n in self.query(
            f"SELECT relname, reltuples::bigint FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname IN ({names})"
        )}

    def _deep_check(self, tables: Iterable[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """The mirror's own digest of every row of ``tables``: its answers, none
        when it did not get to the end, and how it ended."""
        try:
            done = subprocess.run(
                [*self._command(tables), "--verify-parity-deep"], env=self._environment(), capture_output=True, text=True, timeout=self.check_timeout
            )
        except FileNotFoundError:
            raise PostgresError(f"{self.binary} is not installed") from None
        except subprocess.TimeoutExpired:
            return [], {"exit_code": None, "last_lines": [f"no answer in {self.check_timeout:.0f} seconds"]}
        results = _parity_results(done.stdout)
        ended: dict[str, Any] = {"exit_code": done.returncode}
        complete = {result.get("pg_table") for result in results} == set(tables)
        # A failure that names no table is about the check, not about a row.
        if complete and (done.returncode == 0 or any(result.get("matched") is not True for result in results)):
            return results, ended
        lines = [line for line in (done.stdout + "\n" + done.stderr).splitlines() if line.strip()]
        return [], {**ended, "answers": len(results), "last_lines": [line[:300] for line in lines[-5:]]}

    def parity(self, target: TrajectDBTarget, *, compact: bool = True) -> tuple[bool, dict[str, Any]]:
        """V6: every mirrored row against PostgreSQL.

        ``pg-mirror --verify-parity-deep`` compares the tables of up to
        ``MIRROR_CHECK_ROWS`` rows. It reads a table by ``LIMIT … OFFSET …`` over
        all columns, for which TrajectDB sorts the whole table once per page, so
        a larger one took the store down. That one is compared here in ranges of
        its key, and so is one the mirror gave no answer for, or whose key it
        only knows under another type.

        A table that neither way could compare is in ``not_checked`` and never
        in ``different``.
        """
        details: dict[str, Any] = {"tables": len(self.tables)}
        # Without the compaction the length of a table's history is not known.
        there = self.compact(target) if compact else dict.fromkeys(self.tables, MIRROR_CHECK_ROWS + 1)
        here = self._expected_rows()
        small = [table for table in self.tables if max(there[table], here.get(table, 0)) <= MIRROR_CHECK_ROWS]
        results: list[dict[str, Any]] = []
        if small:
            results, ended = self._deep_check(small)
            details |= ended
        answered = {result["pg_table"] for result in results}
        different, unchecked, by_content = [], {}, {"key_type_differs": [], "compared_by_content": []}
        rows = 0

        def read_here(table: str, why: str) -> None:
            nonlocal rows
            try:
                found = self._by_content(table, target)
            except (AdapterError, PostgresError, OSError, ValueError) as exc:
                unchecked[table] = str(exc)[:500]
                return
            by_content[why].append(found)
            rows += found["rows"]
            if found["different"]:
                different.append({"table": table, "rows_different": found["different"], "examples": found["examples"]})

        for result in results:
            if result.get("matched") is True:
                rows += int(result.get("pg_row_count") or 0)
            elif differs_in_key_type_only(result):
                read_here(result["pg_table"], "key_type_differs")
            else:
                rows += int(result.get("pg_row_count") or 0)
                different.append({
                    "table": result["pg_table"], "rows_in_postgres": result.get("pg_row_count"), "rows_in_trajectdb": result.get("trajectdb_row_count"),
                    **{name: len(result.get(name) or []) for name in ("missing_in_trajectdb", "extra_in_trajectdb", "mismatched_pks")},
                })
        for table in self.tables:
            if table not in answered:
                read_here(table, "compared_by_content")
        details["rows"] = rows
        details |= {name: found for name, found in (*by_content.items(), ("different", different), ("not_checked", unchecked)) if found}
        return not different and not unchecked, details

    def _wal_position(self) -> int:
        [[text]] = self.query("SELECT CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn() ELSE pg_current_wal_lsn() END")
        return _lsn(text)

    def bootstrap(
        self, *, max_lag_ms: int, timeout: float, report: Callable[[dict[str, Any]], None], max_wal_lag_bytes: int = MAX_WAL_LAG_BYTES
    ) -> dict[str, Any]:
        """Wait until the mirror has copied every table and every change that
        PostgreSQL has now, and follows the ones after.

        A mirror service that already runs is only waited for (``status_url``).
        Without one it is started here with the service's checkpoint file, and
        stopped again once it has caught up, for the service to go on from.
        """
        limits = {"max_lag_ms": max_lag_ms, "max_wal_lag_bytes": max_wal_lag_bytes, "applied_up_to": self._wal_position(), "timeout": timeout, "report": report}
        if self.status_url:
            return self._wait(self.status_url, None, **limits)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        pathlib.Path(self.checkpoint).parent.mkdir(parents=True, exist_ok=True)
        log = pathlib.Path(self.checkpoint).with_suffix(".log")
        with log.open("ab") as output:
            os.chmod(log, 0o600)
            try:
                process = subprocess.Popen(
                    # It says how far it is as often as it reports that to PostgreSQL.
                    [*self._command(), "--auto-create-publication", "--metrics-bind", f"127.0.0.1:{port}", "--status-interval-secs", "1"],
                    env=self._environment(), stdout=output, stderr=output,
                )
            except FileNotFoundError:
                raise PostgresError(f"{self.binary} is not installed") from None
            try:
                state = self._wait(f"http://127.0.0.1:{port}", process, **limits)
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                    try:
                        process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
        return {**state, "checkpoint": self.checkpoint, "log": str(log)}

    def _wait(
        self, url: str, process: Any, *, max_lag_ms: int, max_wal_lag_bytes: int, applied_up_to: int, timeout: float, report: Callable
    ) -> dict[str, Any]:
        url, deadline, state, behind = url.removesuffix("/status").rstrip("/"), time.monotonic() + timeout, {}, "it gave no answer"
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                raise PostgresError(f"pg-mirror ended with code {process.returncode}; see its log beside the checkpoint")
            state = _status(url)
            behind = _behind(state, max_lag_ms, max_wal_lag_bytes, applied_up_to)
            if not behind:
                report({"mirror": state})
                return state
            time.sleep(0.5)
        raise PostgresError(f"the mirror was not ready within {timeout:.0f} seconds: {behind}. Its state: {state or 'none'}")


def _lsn(text: Any) -> int:
    """A position in PostgreSQL's log, ``16/B374D848``, as a number."""
    high, _, low = str(text or "0/0").partition("/")
    return (int(high, 16) << 32) + int(low or "0", 16)


def _behind(state: Mapping[str, Any], max_lag_ms: int, max_wal_lag_bytes: int, applied_up_to: int) -> str:
    """What the mirror still lacks, "" for nothing.

    The lag in time is that of the last change it took. It is 0 as well while
    hundreds of megabytes of changes wait that it has not looked at."""
    if not state.get("ready"):
        return "it is not ready"
    wal_lag_bytes = state.get("wal_lag_bytes")
    if wal_lag_bytes is None or not state.get("server_wal_end"):
        return "it does not say how much of PostgreSQL's log waits"  # 0 bytes then only means that it has not asked.
    if wal_lag_bytes > max_wal_lag_bytes:
        return f"{wal_lag_bytes} bytes of PostgreSQL's log wait and at most {max_wal_lag_bytes} may"
    if state.get("applied", 0) < applied_up_to:
        return "a change from before this phase began is not applied"
    # A quiet PostgreSQL can leave replication_lag_ms frozen at the age of its
    # last batch. Zero pending WAL plus the position checks above means it is
    # caught up, so that stale age must not keep populate waiting forever.
    if wal_lag_bytes > 0:
        lag_ms = state.get("lag_ms")
        if lag_ms is None or lag_ms > max_lag_ms:
            return f"it is {lag_ms} ms behind and may be {max_lag_ms}"
    return ""


def _parity_results(output: str) -> list[dict[str, Any]]:
    """The mirror's answer, one entry per table: a JSON list on one line."""
    for line in output.splitlines():
        if line.lstrip().startswith("["):
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, list) and all(isinstance(entry, dict) for entry in found):
                return found
    return []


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
    try:
        lag, wal = ((None if status.get(name) is None else int(status[name])) for name in ("replication_lag_ms", "wal_lag_bytes"))
        return {
            "ready": ready == 200, "lag_ms": lag, "wal_lag_bytes": wal, "snapshot_complete": status.get("snapshot_complete"),
            "server_wal_end": _lsn(status.get("server_wal_end_lsn")), "applied": _lsn(status.get("confirmed_flush_lsn")),
        }
    except (TypeError, ValueError):
        return {}


__all__ = ["Mirror", "PostgresError", "libpq_environment"]
