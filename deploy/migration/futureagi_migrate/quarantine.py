"""Legacy rows that TrajectDB cannot hold, set aside by name instead of stopping
the run.

A row lands here when it cannot be converted, or when TrajectDB refuses it with
a 400. A failed connection, a busy server or a limit never puts one here. The
journal keeps the list, and ``quarantine.jsonl`` in the state directory shows it:
the table, the ids of the row, and why. Never its content. The row itself stays
in the legacy store, and ``verify`` counts it as set aside only while it is
listed here in the same version.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import threading
from collections.abc import Iterable, Mapping
from typing import Any

from .journal import StateJournal, utc_now

DEFAULT_LIMIT = 1000
# What converting one row can raise because of what is in the row.
ROW_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OverflowError)


class TooManyQuarantined(RuntimeError):
    """More rows were set aside than the operator allowed."""


def span_identity(row: Mapping[str, Any]) -> str:
    return json.dumps([str(row[name]) for name in ("project_id", "trace_id", "id", "_version")])


def row_identity(raw: Mapping[str, Any]) -> str:
    """One text for one state of a row: a changed row is judged again."""
    text = json.dumps(raw, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.blake2b(text.encode(), digest_size=16).hexdigest()


def reason_of(error: BaseException, names: Iterable[str] = ()) -> str:
    """Why, without the value: a text such as "time data '…' does not match"
    quotes what a customer sent. Only the names of columns stay."""
    known = set(names)
    text = f"{type(error).__name__}: {error}" if isinstance(error, (KeyError, AttributeError)) else str(error)
    text = re.sub(r"(['\"`])(.*?)\1", lambda m: m[0] if m[2] in known else "'…'", text, flags=re.DOTALL)
    return text.splitlines()[0][:300] if text.strip() else type(error).__name__


class Quarantine:
    """The rows that are set aside, over all phases of one state directory."""

    def __init__(self, journal: StateJournal, path: str | os.PathLike[str] | None = None, *, limit: int = DEFAULT_LIMIT):
        if limit < 0:
            raise ValueError("--max-quarantine-rows must be 0 or more")
        self.journal, self.limit = journal, limit
        self.path = pathlib.Path(path) if path else journal.path.with_name("quarantine.jsonl")
        self._lock = threading.Lock()

    def add(self, source: str, identity: str, row: Mapping[str, Any], reason: str, *, scope: str = "") -> None:
        """Set one row aside, or stop the run when that is one too many."""
        with self._lock:
            self.journal.write(
                "INSERT INTO quarantine(source,identity,scope,row,reason,created_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(source,identity) DO UPDATE SET scope=excluded.scope,row=excluded.row,reason=excluded.reason,created_at=excluded.created_at",
                (source, identity, scope, json.dumps(row, default=str), reason, utc_now()),
            )
            if (count := self.count()) > self.limit:
                raise TooManyQuarantined(
                    f"{count} rows cannot be copied and --max-quarantine-rows is {self.limit}. The last one: {source} {json.dumps(row, default=str)}: {reason}."
                    f" All of them, with the reason for each, are in {self.path}"
                )

    def clear(self, source: str, scope: str | None = None) -> None:
        """Before the rows of a table, or of one part of it, are judged again."""
        if scope is None:
            self.journal.write("DELETE FROM quarantine WHERE source = ?", (source,))
        else:
            self.journal.write("DELETE FROM quarantine WHERE source = ? AND scope = ?", (source, scope))

    def known(self, source: str, scope: str | None = None) -> set[str]:
        where, values = ("", (source,)) if scope is None else (" AND scope = ?", (source, scope))
        return {identity for (identity,) in self.journal.read(f"SELECT identity FROM quarantine WHERE source = ?{where}", values)}

    def scopes(self, source: str) -> dict[str, int]:
        return dict(self.journal.read("SELECT scope, count(*) FROM quarantine WHERE source = ? GROUP BY scope", (source,)))

    def count(self, source: str | None = None) -> int:
        where, values = ("", ()) if source is None else (" WHERE source = ?", (source,))
        return self.journal.read(f"SELECT count(*) FROM quarantine{where}", values)[0][0]

    def by_table(self) -> dict[str, int]:
        return dict(self.journal.read("SELECT source, count(*) FROM quarantine GROUP BY source ORDER BY source"))

    def write_receipt(self) -> pathlib.Path | None:
        """``quarantine.jsonl`` as the journal has it now; none without rows."""
        rows = self.journal.read("SELECT source, row, reason, created_at FROM quarantine ORDER BY source, scope, identity")
        if not rows:
            self.path.unlink(missing_ok=True)
            return None
        partial = self.path.with_name(self.path.name + ".partial")
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
            for source, row, reason, at in rows:
                handle.write(json.dumps({"table": source, "row": json.loads(row), "reason": reason, "at": at}) + "\n")
        partial.replace(self.path)
        return self.path

    def summary(self) -> dict[str, Any]:
        """For the result of a phase: nothing is left out in silence."""
        count = self.count()
        return {"rows": count, "tables": self.by_table(), "limit": self.limit, "file": str(self.path) if count else None}


__all__ = ["DEFAULT_LIMIT", "ROW_ERRORS", "Quarantine", "TooManyQuarantined", "reason_of", "row_identity", "span_identity"]
