"""Host-side pin and outcome protocol for the post-migration 0108 remedy."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from .install import DISTRIBUTED_ONLY_SERVICES, STANDALONE_ONLY_SERVICES, CommandResult

SQL_PATH = "docs/release/sql/0108_app_organization_fk_cascade.sql"
SQL_SHA256 = "b4177bf8f8dcfd6bfc1d8fb87ba6952ebd0a54fb66c3e51f28a95c730ebcbda9"
COMMAND = ("python", "manage.py", "update_safety_0108", "--sql", "-")
OUTCOME_PREFIX = "UPDATE-SAFETY-0108 outcome="
CONTINUE_WORDS = frozenset({"applied", "already-cascades", "not-applicable"})
STOPPED_WORDS = frozenset(
    {
        "stopped-sql-changed",
        "stopped-sql-shape",
        "stopped-tables-not-found",
        "stopped-schema-mismatch",
        "stopped-applied-state-mismatch",
        "stopped-key-count",
        "stopped-key-shape",
        "stopped-key-action",
        "stopped-lock-timeout",
        "stopped-statement-timeout",
        "stopped-no-outcome",
        "stopped-connection-failed",
        "stopped-database-error",
        "stopped-commit-unknown",
    }
)
RUNNER_FAILED = "stopped-runner-failed"
COMMIT_UNKNOWN = "stopped-commit-unknown"
# Stops after which the key may or may not have changed.
UNKNOWN_WORDS = frozenset({RUNNER_FAILED, COMMIT_UNKNOWN})
SQL_MISSING = "stopped-sql-missing"
_CONSTRAINT = "foreign key agentcc_mcp_upstream_client.app_organization_id"


def load_sql(root: Path) -> bytes | str:
    """Read once; only the bytes that passed the pin may reach Compose."""
    try:
        sql = (root / SQL_PATH).read_bytes()
    except OSError:
        return SQL_MISSING
    return (
        sql if hashlib.sha256(sql).hexdigest() == SQL_SHA256 else "stopped-sql-changed"
    )


_MARKER = "UPDATE-SAFETY-0108"


def parse(result: CommandResult) -> str:
    """Return the runner's one outcome word, or stopped-runner-failed.

    Django may print startup lines on either stream; lines that never mention
    the marker are ignored. Every line that does mention it, on either stream,
    is an outcome candidate: there must be exactly one, on stdout, and it must
    be exactly the prefix and a known word, with the exit code that word
    implies. Two outcome lines (even one malformed or forged-looking), or none,
    stop the update. Only the word leaves this function, never the raw output.
    """
    # Split on LF only: Unicode line separators inside a startup record must not
    # turn an embedded marker into a line of its own.
    stdout = [line.rstrip("\r") for line in result.stdout.split("\n")]
    candidates = [line for line in stdout if _MARKER in line]
    if len(candidates) != 1 or _MARKER in result.stderr:
        return RUNNER_FAILED
    (line,) = candidates
    word = line[len(OUTCOME_PREFIX) :] if line.startswith(OUTCOME_PREFIX) else ""
    if word not in CONTINUE_WORDS and word not in STOPPED_WORDS:
        return RUNNER_FAILED
    expected = 0 if word in CONTINUE_WORDS else 3
    return word if result.returncode == expected else RUNNER_FAILED


def run(installation) -> str:
    """The one runner entry, for a forward update and for its recovery alike.

    Check the pin before anything reaches Compose (no database contact on a
    mismatch), send the checked bytes once to the app service, and return the
    single parsed outcome word. Output and exception text stay private.
    """
    sql = load_sql(installation.root)
    if not isinstance(sql, bytes):
        return sql
    service = (
        STANDALONE_ONLY_SERVICES[0]
        if installation.mode == "standalone"
        else DISTRIBUTED_ONLY_SERVICES[0]
    )
    try:
        result = installation.compose_run(
            "exec",
            "-T",
            "-e",
            "SERVICE_TYPE=bootstrap",
            "-e",
            "STARTUP_DB_MUTATION_MODE=operator",
            service,
            *COMMAND,
            check=False,
            input=sql,
        )
        return parse(result)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
    ):  # stdout, stderr and execution exceptions are private
        return RUNNER_FAILED


def operator_lines() -> frozenset:
    """Every fixed line operator_line can produce (the only recordable values)."""
    return frozenset(
        operator_line(word)
        for word in CONTINUE_WORDS | STOPPED_WORDS | {RUNNER_FAILED, SQL_MISSING}
    )


def operator_line(word: str) -> str:
    if word in CONTINUE_WORDS:
        return f"UPDATE-SAFETY-0108 remedy: {word} ({_CONSTRAINT})"
    if word not in STOPPED_WORDS and word not in (RUNNER_FAILED, SQL_MISSING):
        word = RUNNER_FAILED
    if word in UNKNOWN_WORDS:
        return (
            f"UPDATE-SAFETY-0108 remedy stopped: {word}; the result for {_CONSTRAINT} is unknown. "
            "See docs/release/UPDATE-SAFETY-0108.md"
        )
    return (
        f"UPDATE-SAFETY-0108 remedy stopped: {word}; {_CONSTRAINT} was not changed. "
        "See docs/release/UPDATE-SAFETY-0108.md"
    )
