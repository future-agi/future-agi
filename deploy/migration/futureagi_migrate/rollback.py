"""What TrajectDB took since the cutover, as files for the way back.

This is an archive and no restore: nothing here writes to the legacy store, and
no result of it says that it did. The rows keep TrajectDB's own columns.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from .adapters import encoded


@dataclass(frozen=True)
class RollbackReceipt:
    t_cut_ns: int
    started_at: str
    finished_at: str
    # Per table: rows written or changed since the cutover, and rows deleted.
    rows: dict[str, int]
    deleted: dict[str, int]
    # Tables that do not say when a row was written: every row of theirs is in
    # the file, also the ones the legacy store has.
    whole_tables: tuple[str, ...]
    sha256: dict[str, str]
    verified: bool

    def as_dict(self) -> dict[str, Any]:
        return {"schema": "futureagi.rollback.v2", "legacy_store_written": False, **asdict(self)}


class DeltaReader(Protocol):
    def rows_after(self, t_cut_ns: int, table: str | None = None) -> Iterable[Mapping[str, Any]]: ...

    def is_whole(self, t_cut_ns: int, table: str) -> bool: ...


def _write(path: pathlib.Path, rows: Iterable[Mapping[str, Any]]) -> tuple[int, str]:
    """The rows as they are, one JSON line each."""
    digest, count = hashlib.sha256(), 0
    with path.open("wb") as handle:
        for row in rows:
            line = encoded(row)
            handle.write(line)
            digest.update(line)
            count += 1
    return count, digest.hexdigest()


def _file_digest(path: pathlib.Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def export_reverse_delta(
    reader: DeltaReader,
    *,
    t_cut_ns: int,
    tables: Iterable[str],
    output_dir: str | pathlib.Path,
    deleted: Callable[[str], Iterable[Mapping[str, Any]]] = lambda table: (),
) -> RollbackReceipt:
    """``<table>.jsonl`` with the rows since ``t_cut_ns`` and, where rows were
    deleted, ``<table>.deleted.jsonl`` with their keys."""
    out, started = pathlib.Path(output_dir), datetime.now(timezone.utc).isoformat()
    out.mkdir(parents=True, exist_ok=True)
    rows, gone, whole, hashes = {}, {}, [], {}
    for table in tables:
        rows[table], hashes[f"{table}.jsonl"] = _write(out / f"{table}.jsonl", reader.rows_after(t_cut_ns, table))
        if reader.is_whole(t_cut_ns, table):
            whole.append(table)
        name = f"{table}.deleted.jsonl"
        gone[table], digest = _write(out / name, deleted(table))
        if gone[table]:
            hashes[name] = digest
        else:
            (out / name).unlink()
    receipt = RollbackReceipt(
        t_cut_ns=t_cut_ns, started_at=started, finished_at=datetime.now(timezone.utc).isoformat(), rows=rows, deleted=gone,
        whole_tables=tuple(whole), sha256=hashes,
        verified=all(_file_digest(out / name) == digest for name, digest in hashes.items()),
    )
    (out / "rollback_receipt.json").write_text(json.dumps(receipt.as_dict(), indent=2, sort_keys=True) + "\n")
    return receipt


__all__ = ["DeltaReader", "RollbackReceipt", "export_reverse_delta"]
