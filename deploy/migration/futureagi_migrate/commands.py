"""Command lines of the TrajectDB tools, for the version that will run them.

An option a version does not know ends its process, or worse is taken for
something else. So a newer option is only written for a server that has it, and
asking for one on an older server is an error here, before anything starts.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

BASELINE_VERSION = "1.14.2"
# option -> the first version with it
SINCE = {
    "--broadcast-tables": "1.14.10",
    "--compat-columns peerdb-typed": "1.14.10",
    "--snapshot-synced-at": "1.14.10",
}


class UnsupportedOption(ValueError):
    """The target version does not have a requested option."""


def version_key(version: str) -> tuple[int, int, int]:
    """``v1.14.10`` is newer than ``1.14.9``; text would order them wrongly."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", version.strip())
    if not match:
        raise ValueError(f"not a TrajectDB version: {version!r}")
    major, minor, patch = map(int, match.groups())
    return major, minor, patch


def supports(option: str, version: str) -> bool:
    return version_key(version) >= version_key(SINCE[option])


def _require(option: str, version: str) -> None:
    if not supports(option, version):
        raise UnsupportedOption(
            f"{option} needs TrajectDB {SINCE[option]}, the target is {version}"
        )


def bulk_convert_command(
    *,
    out_dir: str,
    shards: int,
    cutoff_ts: str,
    spans: Iterable[str] = (),
    companions: dict[str, str] | None = None,
    broadcast_tables: str | None = None,
    version: str = BASELINE_VERSION,
    binary: str = "trajectdb",
) -> list[str]:
    """``bulk-convert`` for ``spans`` files and companion tables.

    ``broadcast_tables`` (``default``, or a list) writes the broadcast tables to
    every shard. A version without it must never convert them: their rows would
    reach one shard only (see ``routing.BROADCAST_DIMENSION_TABLES``).
    """
    from .routing import BROADCAST_DIMENSION_TABLES, CURATED_TABLES

    companions = dict(companions or {})
    command = [binary, "bulk-convert", "--shards", str(shards)]
    command += ["--cutoff-ts", cutoff_ts, "--out-dir", out_dir]
    if broadcast_tables:
        _require("--broadcast-tables", version)
        command += ["--broadcast-tables", broadcast_tables]
    elif wrong := sorted({*BROADCAST_DIMENSION_TABLES, *CURATED_TABLES} & set(companions)):
        raise UnsupportedOption(
            f"{', '.join(wrong)} must reach every shard: use --broadcast-tables "
            f"(TrajectDB {SINCE['--broadcast-tables']}) or the coordinator"
        )
    if "traces" in companions:
        raise ValueError("traces is a read-only rollup: load curated_traces instead")
    for path in spans:
        command += ["--spans", path]
    for table, path in companions.items():
        command += ["--companion", f"{table}={path}"]
    return command


def pg_mirror_command(
    *,
    target_url: str,
    slot: str,
    publication: str,
    tables: Iterable[str],
    checkpoint: str,
    compat_columns: str | None = None,
    snapshot_synced_at: str | None = None,
    version: str = BASELINE_VERSION,
    binary: str = "trajectdb",
) -> list[str]:
    """``pg-mirror`` into ``pg_<table>``. The PostgreSQL connection comes from
    its environment, never from the command line, which other users can read.

    Without a choice, a version that has them gets ``peerdb-typed`` columns and
    ``epoch`` as the time of copied rows, so that the first copy does not look
    like a change made now. Older ones get ``peerdb``.
    """
    typed = supports("--compat-columns peerdb-typed", version)
    compat_columns = compat_columns or ("peerdb-typed" if typed else "peerdb")
    if compat_columns == "peerdb-typed":
        _require("--compat-columns peerdb-typed", version)
    if snapshot_synced_at is None and supports("--snapshot-synced-at", version):
        snapshot_synced_at = "epoch"
    command = [binary, "pg-mirror", "--target-url", target_url]
    command += ["--slot", slot, "--publication", publication]
    command += ["--tables", ",".join(tables), "--checkpoint", checkpoint]
    command += ["--compat-columns", compat_columns, "--target-prefix", "pg_"]
    if snapshot_synced_at:
        _require("--snapshot-synced-at", version)
        command += ["--snapshot-synced-at", snapshot_synced_at]
    return command


__all__ = ["BASELINE_VERSION", "SINCE", "UnsupportedOption", "bulk_convert_command", "pg_mirror_command", "supports", "version_key"]
