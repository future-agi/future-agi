"""One mirrored table, compared row by row, where ``pg-mirror`` cannot.

``pg-mirror --verify-parity-deep`` compares keys with their type. A store that
an earlier release set up holds the ``bigint`` key of ``usage_apicalllog`` as
text, so ``[100]`` never meets ``["100"]``: every row counts as missing and as
extra, whatever is in it. A large table it cannot compare at all. Then the rows
are read here from both sides and compared by what they say. Nothing is let off
because its key looks right.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .adapters import AdapterError, TrajectDBTarget, batches, in_order, sql_name, sql_text

_BLOCK = 2000


def _keys(listed: Iterable[Any]) -> set[tuple[str, ...]]:
    found = set()
    for key in listed:
        parts = json.loads(key) if isinstance(key, str) else key
        found.add(tuple(map(str, parts if isinstance(parts, list) else [parts])))
    return found


def differs_in_key_type_only(result: Mapping[str, Any]) -> bool:
    """Whether a table's result of the deep check is the false drift: the same
    keys missing and extra, once as numbers and once as text."""
    missing, extra = result.get("missing_in_trajectdb") or [], result.get("extra_in_trajectdb") or []
    if not missing or result.get("mismatched_pks") or result.get("pg_row_count") != result.get("trajectdb_row_count"):
        return False
    try:
        return set(map(str, missing)).isdisjoint(map(str, extra)) and _keys(missing) == _keys(extra)
    except ValueError:
        return False


def _instant(text: str) -> str:
    text = text.replace("T", " ").removesuffix("Z").removesuffix("+00:00").removesuffix("+00")
    return text.rstrip("0").rstrip(".") if "." in text else text


def same_value(written: str | None, stored: Any, *, nullable: bool = True) -> bool:
    """PostgreSQL's text of a value against what the mirror stored for it."""
    if written is None:
        return stored is None or (not nullable and stored in ("", 0, False, "{}"))
    if stored is None:
        return False
    if isinstance(stored, bool):
        return written in (("true", "t") if stored else ("false", "f"))
    text = stored if isinstance(stored, str) else json.dumps(stored)
    if written == text or _instant(written) == _instant(text):
        return True
    try:
        number, other = Decimal(written), Decimal(text)
        # A numeric with more digits than a Float64 has was rounded into one.
        return number == other or (isinstance(stored, float) and float(number) == stored)
    except InvalidOperation:
        pass
    try:
        return written[:1] in "{[" and json.loads(written) == (json.loads(stored) if isinstance(stored, str) else stored)
    except ValueError:
        return False


class _Stored:
    """The live rows of a mirrored table, in ranges of its key."""

    def __init__(self, target: TrajectDBTarget, table: str, key: str, *, number: bool):
        self.target, self.key, self.number = target, key, number
        self._from = f"FROM {sql_name(table)} FINAL WHERE _peerdb_is_deleted = 0"

    def order(self, value: Any) -> Any:
        """What both stores sort a key by: a number, or the bytes of a text."""
        return int(value) if self.number else str(value).encode()

    def _range(self, after: Any, last: Any) -> str:
        return "".join(
            f" AND {sql_name(self.key)} {sign} {int(value) if self.number else sql_text(value)}"
            for sign, value in ((">", after), ("<=", last)) if value is not None
        )

    def count(self, after: Any) -> int:
        return int(self.target.one(f"SELECT count() AS n {self._from}{self._range(after, None)}")["n"])

    def read(self, after: Any, keys: list[Any]) -> list[dict[str, Any]]:
        """The rows after ``after`` up to the last of ``keys``. TrajectDB finds
        a range through its index. It is as small as ``keys``, and smaller when
        the rows are too large to be held at once."""
        last, limit = keys[-1], 2 * len(keys) + 100
        try:
            rows = list(self.target.query(f"SELECT * {self._from}{self._range(after, last)} ORDER BY {sql_name(self.key)} LIMIT {limit}"))
        except AdapterError as exc:
            if not exc.too_heavy or len(keys) == 1:
                raise
            half = len(keys) // 2
            return self.read(after, keys[:half]) + self.read(keys[half - 1], keys[half:])
        while rows and len(rows) % limit == 0:  # Rows that PostgreSQL does not have.
            more = list(self.target.query(f"SELECT * {self._from}{self._range(rows[-1][self.key], last)} ORDER BY {sql_name(self.key)} LIMIT {limit}"))
            if not more:
                break
            rows += more
        return rows

    def first(self, after: Any, limit: int) -> list[dict[str, Any]]:
        return list(self.target.query(f"SELECT {sql_name(self.key)} {self._from}{self._range(after, None)} ORDER BY {sql_name(self.key)} LIMIT {limit}"))


def compare_table(
    copy_out: Callable[[str], Iterator[dict[str, Any]]], columns: list[str], key: str, table: str, target: TrajectDBTarget, *, workers: int = 1
) -> dict[str, Any]:
    """Every row of one table, a range of keys at a time on both sides.
    ``copy_out`` streams a PostgreSQL query as rows. Names keys and columns,
    never a value. Raises when the rows cannot be put in one order."""
    stored_table = f"pg_{table}"
    kinds = {row["name"]: row["type"] for row in target.query(f"SELECT name, type FROM system.columns WHERE table = {sql_text(stored_table)}")}
    out: dict[str, Any] = {"table": table, "compared_by": "content", "rows": 0, "different": 0, "examples": []}
    kind = kinds.get(key, "")
    if not kinds:
        return {**out, "different": 1, "examples": [{"reason": f"the target has no table {stored_table}"}]}
    number = kind.removeprefix("Nullable(").startswith(("Int", "UInt"))
    if not number and "String" not in kind:
        raise ValueError(f"{stored_table}.{key} is {kind or 'missing'}, and rows are only read in the order of a text or a whole number")

    def differ(row_key: str, **why: Any) -> None:
        out["different"] += 1
        if len(out["examples"]) < 5:
            out["examples"].append({"key": row_key, **why})

    def quoted(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    listed = ", ".join(f"{quoted(name)}::text AS {quoted(name)}" for name in columns)
    order = f"t.{quoted(key)}" if number else f't.{quoted(key)}::text COLLATE "C"'
    stored, after = _Stored(target, stored_table, key, number=number), None

    def blocks() -> Iterator[tuple[Any, list[dict[str, Any]]]]:
        nonlocal after
        for block in batches(copy_out(f"SELECT {listed} FROM public.{quoted(table)} AS t ORDER BY {order}"), _BLOCK):
            before, after = after, block[-1][key]
            yield before, block

    def read(item: tuple[Any, list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], dict[Any, dict[str, Any]]]:
        before, block = item
        return block, {stored.order(row[key]): row for row in stored.read(before, [row[key] for row in block])}

    for block, there in in_order(read, blocks(), workers):
        for a in block:
            b = there.pop(stored.order(a[key]), None)
            if b is None:
                differ(a[key], missing_in="trajectdb")
                continue
            out["rows"] += 1
            wrong = [name for name in columns if name not in kinds or not same_value(a[name], b.get(name), nullable="Nullable" in kinds[name])]
            if wrong:
                differ(a[key], columns=wrong)
        for _, b in sorted(there.items()):
            differ(str(b[key]), missing_in="postgres")
    if rest := stored.count(after):  # After the last key PostgreSQL has.
        for row in stored.first(after, 5):
            differ(str(row[key]), missing_in="postgres")
        out["different"] += max(rest - 5, 0)
    return out


__all__ = ["compare_table", "differs_in_key_type_only", "same_value"]
