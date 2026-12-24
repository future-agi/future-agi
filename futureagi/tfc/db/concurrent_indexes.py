"""Resumable PostgreSQL concurrent index operations for Django migrations.

An interrupted concurrent index operation (``SIGKILL``, pod restart, or a
``lock_timeout`` / ``statement_timeout`` while waiting for an older snapshot)
can leave either:

- an ``INVALID`` catalog entry in ``pg_index`` (``NOT indisvalid`` or
  ``NOT indisready``), or
- a finished, valid index that was never recorded in ``django_migrations``.

On the next ``manage.py migrate``, stock ``AddIndexConcurrently`` fails with
``DuplicateTable`` until an operator removes the leftover index by hand.
Similarly, an interrupted concurrent removal can leave the index already gone
before the migration row is recorded.

This module wraps Django's ``AddIndexConcurrently`` and
``RemoveIndexConcurrently`` operations once at startup (idempotently, right
alongside ``install_migration_timeouts``):

- Inspects ``pg_index`` strictly scoped to the target table in the target
  schema (never touching an index on another table or in another schema).
- When adding an index concurrently:
  - If a matching-name index on that table is ``INVALID`` (``NOT indisvalid``
    or ``NOT indisready``), lifts ``lock_timeout`` and ``statement_timeout``
    temporarily, removes the broken index concurrently via Django's schema
    editor, rebuilds it, and always restores the original timeouts.
  - If a matching-name index on that table is valid (``indisvalid`` and
    ``indisready``), compares its catalog metadata and normalized definition
    (uniqueness, access method, key columns/expressions/ordering/opclasses,
    ``INCLUDE`` columns, ``WITH`` storage options, and ``WHERE`` predicate)
    against the expected index. If they match, keeps the existing index so
    the migration can be recorded; if they differ (or cannot be verified),
    raises a clear ``RuntimeError`` without altering the existing index.
  - On a normal first run (no index with that name on that table), lifts
    ``lock_timeout`` and ``statement_timeout`` only for the duration of the
    concurrent build and always restores them afterward (including on error).
- When removing an index concurrently (``RemoveIndexConcurrently`` forward or
  ``AddIndexConcurrently`` reverse):
  - If the index is already absent on that table in the target schema, treats
    the removal as already complete so the migration can be recorded.
  - Otherwise lifts ``lock_timeout`` and ``statement_timeout`` only while
    removing the index concurrently and always restores them afterward.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Any

logger = logging.getLogger(__name__)

_MARK = "_resumable_concurrent_index"
_LOCK = threading.Lock()
_TIMEOUT_SETTINGS: tuple[str, ...] = ("lock_timeout", "statement_timeout")

_SIMPLE_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

_INDEX_LOOKUP_CURRENT_SCHEMA_SQL = """
SELECT
    idx_ns.nspname,
    pg_idx.indisvalid,
    pg_idx.indisready,
    pg_idx.indisunique,
    am.amname,
    pg_idx.indnkeyatts,
    pg_idx.indnatts,
    pg_get_indexdef(idx_cls.oid)
FROM pg_index AS pg_idx
JOIN pg_class AS idx_cls ON idx_cls.oid = pg_idx.indexrelid
JOIN pg_namespace AS idx_ns ON idx_ns.oid = idx_cls.relnamespace
JOIN pg_class AS tbl_cls ON tbl_cls.oid = pg_idx.indrelid
JOIN pg_am AS am ON am.oid = idx_cls.relam
WHERE idx_cls.relname = %s
  AND tbl_cls.relname = %s
  AND idx_ns.nspname = current_schema()
  AND tbl_cls.relnamespace = idx_ns.oid
"""

_INDEX_LOOKUP_EXPLICIT_SCHEMA_SQL = """
SELECT
    idx_ns.nspname,
    pg_idx.indisvalid,
    pg_idx.indisready,
    pg_idx.indisunique,
    am.amname,
    pg_idx.indnkeyatts,
    pg_idx.indnatts,
    pg_get_indexdef(idx_cls.oid)
FROM pg_index AS pg_idx
JOIN pg_class AS idx_cls ON idx_cls.oid = pg_idx.indexrelid
JOIN pg_namespace AS idx_ns ON idx_ns.oid = idx_cls.relnamespace
JOIN pg_class AS tbl_cls ON tbl_cls.oid = pg_idx.indrelid
JOIN pg_am AS am ON am.oid = idx_cls.relam
WHERE idx_cls.relname = %s
  AND tbl_cls.relname = %s
  AND idx_ns.nspname = %s
  AND tbl_cls.relnamespace = idx_ns.oid
"""


@dataclass(frozen=True)
class ExistingIndexInfo:
    """PostgreSQL catalog snapshot for one index on one table in one schema."""

    schema_name: str
    is_valid: bool
    is_ready: bool
    is_unique: bool
    access_method: str
    num_key_atts: int
    num_atts: int
    indexdef: str

    @property
    def is_usable(self) -> bool:
        return self.is_valid and self.is_ready


@dataclass(frozen=True)
class _Token:
    kind: str  # "ident", "str", "num", "op", "punct"
    value: str
    quoted: bool = False

    def is_kw(self, keyword: str) -> bool:
        return (
            self.kind == "ident" and not self.quoted and self.value.lower() == keyword
        )


@dataclass(frozen=True)
class _ParsedKeyItem:
    expr: Any
    collation: str | None
    opclass: str | None
    direction: str | None
    nulls: str | None


@dataclass(frozen=True)
class _ParsedIndexDef:
    unique: bool
    method: str
    keys: tuple[_ParsedKeyItem, ...]
    include: tuple[str, ...]
    nulls_not_distinct: bool
    options: frozenset[tuple[str, str]]
    predicate: Any


class _IndexDefParseError(ValueError):
    """Raised when an index definition cannot be parsed unambiguously."""


def _split_table_name(db_table: str) -> tuple[str | None, str]:
    """Return ``(schema_name_or_none, table_name)`` from Django's ``db_table``."""
    cleaned = db_table.strip()
    if "." not in cleaned:
        return None, cleaned.strip('"')
    parts = [part.strip().strip('"') for part in cleaned.split(".", 1)]
    if len(parts) == 2 and parts[0] and parts[1]:
        return parts[0], parts[1]
    return None, cleaned.strip('"')


def _inspect_index(
    connection: Any,
    *,
    table_name: str,
    index_name: str,
) -> ExistingIndexInfo | None:
    """Look up ``index_name`` strictly on ``table_name`` in the target schema."""
    schema_name, bare_table = _split_table_name(table_name)
    with connection.cursor() as cursor:
        if schema_name is None:
            cursor.execute(_INDEX_LOOKUP_CURRENT_SCHEMA_SQL, [index_name, bare_table])
        else:
            cursor.execute(
                _INDEX_LOOKUP_EXPLICIT_SCHEMA_SQL,
                [index_name, bare_table, schema_name],
            )
        row = cursor.fetchone()
    if row is None:
        return None
    return ExistingIndexInfo(
        schema_name=str(row[0]),
        is_valid=bool(row[1]),
        is_ready=bool(row[2]),
        is_unique=bool(row[3]),
        access_method=str(row[4]).lower(),
        num_key_atts=int(row[5]),
        num_atts=int(row[6]),
        indexdef=str(row[7]),
    )


def _is_connection_closed(connection: Any) -> bool:
    raw = getattr(connection, "connection", None)
    if raw is None:
        return False
    return bool(getattr(raw, "closed", False))


@contextmanager
def _without_timeouts(connection: Any) -> Iterator[None]:
    """Lift ``lock_timeout`` and ``statement_timeout`` only inside the block.

    Restores the exact prior setting values in ``finally``, including when the
    wrapped concurrent operation raises. Never masks an in-flight exception if
    the underlying connection was closed by a fatal database error.
    """
    saved: list[tuple[str, str]] = []
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
        )
        row = cursor.fetchone()
        if row is not None:
            for name, current_val in zip(_TIMEOUT_SETTINGS, row, strict=True):
                value_str = str(current_val)
                if value_str != "0":
                    saved.append((name, value_str))
        for name, _prev in saved:
            cursor.execute("SELECT set_config(%s, '0', false)", [name])

    exc_in_flight = False
    try:
        yield
    except BaseException:
        exc_in_flight = True
        raise
    finally:
        if saved and not _is_connection_closed(connection):
            try:
                with connection.cursor() as cursor:
                    for name, prev in saved:
                        cursor.execute("SELECT set_config(%s, %s, false)", [name, prev])
            except Exception:
                if not exc_in_flight:
                    raise
                logger.warning(
                    "Failed to restore migration timeouts %s after error",
                    [name for name, _ in saved],
                    exc_info=True,
                )


def _norm_ident(token: _Token) -> str:
    if not token.quoted:
        return token.value.lower()
    if _SIMPLE_IDENT_RE.fullmatch(token.value):
        return token.value
    return f'"{token.value}"'


def _tokenize_sql(sql: str) -> list[_Token]:
    tokens: list[_Token] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        buf.append('"')
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    buf.append(sql[i])
                    i += 1
            else:
                raise _IndexDefParseError("Unterminated double-quoted identifier")
            tokens.append(_Token("ident", "".join(buf), quoted=True))
            continue
        if ch == "'" or (ch in ("E", "e") and i + 1 < n and sql[i + 1] == "'"):
            is_escaped = ch in ("E", "e")
            if is_escaped:
                i += 1
            i += 1
            buf = []
            while i < n:
                if is_escaped and sql[i] == "\\" and i + 1 < n:
                    buf.append(sql[i + 1])
                    i += 2
                elif sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        buf.append("'")
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    buf.append(sql[i])
                    i += 1
            else:
                raise _IndexDefParseError("Unterminated string literal")
            tokens.append(_Token("str", "".join(buf)))
            continue
        if ch.isdigit():
            start = i
            while i < n and sql[i].isdigit():
                i += 1
            if i < n and sql[i] == "." and i + 1 < n and sql[i + 1].isdigit():
                i += 1
                while i < n and sql[i].isdigit():
                    i += 1
            tokens.append(_Token("num", sql[start:i]))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$")):
                i += 1
            tokens.append(_Token("ident", sql[start:i], quoted=False))
            continue
        if ch in "()[],.;":
            tokens.append(_Token("punct", ch))
            i += 1
            continue
        # Multi-character PostgreSQL operators (longest match first).
        matched_op: str | None = None
        for op in (
            "->>",
            "#>>",
            "::",
            "<>",
            "!=",
            "<=",
            ">=",
            "->",
            "#>",
            "||",
            "@>",
            "<@",
            "?&",
            "?|",
            "!~*",
            "!~",
            "~*",
        ):
            if sql.startswith(op, i):
                matched_op = op
                break
        if matched_op is not None:
            tokens.append(_Token("op", matched_op))
            i += len(matched_op)
            continue
        if ch in "=<>+-*/%~?!@#^&|`":
            tokens.append(_Token("op", ch))
            i += 1
            continue
        raise _IndexDefParseError(f"Unexpected character {ch!r} in index definition")
    return tokens


_COMPARISON_OPS = frozenset(
    {
        "=",
        "<>",
        "!=",
        "<",
        "<=",
        ">",
        ">=",
        "@>",
        "<@",
        "?",
        "?&",
        "?|",
        "~",
        "~*",
        "!~",
        "!~*",
    }
)
_ADDITIVE_OPS = frozenset({"+", "-", "||"})
_MULTIPLICATIVE_OPS = frozenset({"*", "/", "%"})
_JSON_OPS = frozenset({"->", "->>", "#>", "#>>"})

_MULTIWORD_PG_TYPES: tuple[tuple[str, ...], ...] = (
    ("timestamp", "with", "time", "zone"),
    ("timestamp", "without", "time", "zone"),
    ("time", "with", "time", "zone"),
    ("time", "without", "time", "zone"),
    ("character", "varying"),
    ("bit", "varying"),
    ("double", "precision"),
)


class _SqlExprParser:
    """Recursive-descent parser producing canonical AST tuples for index expressions."""

    def __init__(self, tokens: list[_Token], table_name: str | None = None) -> None:
        self.tokens = tokens
        self.pos = 0
        self.table_name = table_name

    def peek(self, offset: int = 0) -> _Token | None:
        idx = self.pos + offset
        if 0 <= idx < len(self.tokens):
            return self.tokens[idx]
        return None

    def take(self) -> _Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def match_kw(self, keyword: str) -> bool:
        tok = self.peek()
        if tok is not None and tok.is_kw(keyword):
            self.pos += 1
            return True
        return False

    def match_punct(self, char: str) -> bool:
        tok = self.peek()
        if tok is not None and tok.kind == "punct" and tok.value == char:
            self.pos += 1
            return True
        return False

    def expect_punct(self, char: str) -> None:
        if not self.match_punct(char):
            raise _IndexDefParseError(f"Expected {char!r} at token {self.pos}")

    def parse_expr(self) -> Any:
        return self._parse_or()

    def _parse_or(self) -> Any:
        items = [self._parse_and()]
        while self.match_kw("or"):
            items.append(self._parse_and())
        return self._flatten("or", items)

    def _parse_and(self) -> Any:
        items = [self._parse_not()]
        while self.match_kw("and"):
            items.append(self._parse_not())
        return self._flatten("and", items)

    @staticmethod
    def _flatten(op: str, items: list[Any]) -> Any:
        if len(items) == 1:
            return items[0]
        flat: list[Any] = []
        for item in items:
            if isinstance(item, tuple) and len(item) == 2 and item[0] == op:
                flat.extend(item[1])
            else:
                flat.append(item)
        return (op, tuple(flat))

    def _parse_not(self) -> Any:
        if self.match_kw("not"):
            return ("not", self._parse_not())
        return self._parse_comparison()

    def _parse_comparison(self) -> Any:
        left = self._parse_additive()
        tok = self.peek()
        if tok is None:
            return left

        if tok.is_kw("is"):
            self.take()
            negated = self.match_kw("not")
            if self.match_kw("null"):
                return ("is_not_null" if negated else "is_null", left)
            if self.match_kw("true"):
                return ("is_not_true" if negated else "is_true", left)
            if self.match_kw("false"):
                return ("is_not_false" if negated else "is_false", left)
            if self.match_kw("distinct") and self.match_kw("from"):
                right = self._parse_additive()
                return (
                    "is_not_distinct_from" if negated else "is_distinct_from",
                    left,
                    right,
                )
            raise _IndexDefParseError("Unsupported IS predicate")

        if tok.is_kw("not") and (
            (nxt := self.peek(1)) is not None
            and (nxt.is_kw("in") or nxt.is_kw("like") or nxt.is_kw("ilike"))
        ):
            self.take()
            negated = True
            tok = self.peek()
        else:
            negated = False

        if tok is not None and tok.is_kw("in"):
            self.take()
            self.expect_punct("(")
            values = self._parse_expr_list(")")
            return self._normalize_in(left, values, negated=negated)

        if tok is not None and (tok.is_kw("like") or tok.is_kw("ilike")):
            op_name = self.take().value.lower()
            right = self._parse_additive()
            return (f"not_{op_name}" if negated else op_name, left, right)

        if tok is not None and tok.kind == "op" and tok.value in _COMPARISON_OPS:
            op = self.take().value
            if op == "!=":
                op = "<>"
            # Normalize Postgres `= ANY (ARRAY[...])` / `<> ALL (ARRAY[...])`
            # into the same AST node as SQL `IN (...)` / `NOT IN (...)`.
            quant = self.peek()
            if quant is not None and (quant.is_kw("any") or quant.is_kw("all")):
                q_name = self.take().value.lower()
                self.expect_punct("(")
                rhs = self.parse_expr()
                self.expect_punct(")")
                if (
                    isinstance(rhs, tuple)
                    and len(rhs) == 2
                    and rhs[0] == "array"
                    and op == "="
                    and q_name == "any"
                ):
                    return self._normalize_in(left, list(rhs[1]), negated=False)
                if (
                    isinstance(rhs, tuple)
                    and len(rhs) == 2
                    and rhs[0] == "array"
                    and op == "<>"
                    and q_name == "all"
                ):
                    return self._normalize_in(left, list(rhs[1]), negated=True)
                return ("quant_cmp", op, q_name, left, rhs)
            right = self._parse_additive()
            return ("cmp", op, left, right)

        return left

    @staticmethod
    def _normalize_in(left: Any, values: list[Any], *, negated: bool) -> Any:
        if len(values) == 1:
            return ("cmp", "<>" if negated else "=", left, values[0])
        return ("not_in" if negated else "in", left, tuple(values))

    def _parse_additive(self) -> Any:
        left = self._parse_multiplicative()
        while (
            (tok := self.peek()) is not None
            and tok.kind == "op"
            and tok.value in _ADDITIVE_OPS
        ):
            op = self.take().value
            right = self._parse_multiplicative()
            left = ("bin", op, left, right)
        return left

    def _parse_multiplicative(self) -> Any:
        left = self._parse_json()
        while (
            (tok := self.peek()) is not None
            and tok.kind == "op"
            and tok.value in _MULTIPLICATIVE_OPS
        ):
            op = self.take().value
            right = self._parse_json()
            left = ("bin", op, left, right)
        return left

    def _parse_json(self) -> Any:
        left = self._parse_unary()
        while (
            (tok := self.peek()) is not None
            and tok.kind == "op"
            and tok.value in _JSON_OPS
        ):
            op = self.take().value
            right = self._parse_unary()
            left = ("bin", op, left, right)
        return left

    def _parse_unary(self) -> Any:
        tok = self.peek()
        if tok is not None and tok.kind == "op" and tok.value in ("+", "-"):
            op = self.take().value
            operand = self._parse_unary()
            if (
                op == "-"
                and isinstance(operand, tuple)
                and len(operand) == 2
                and operand[0] == "num"
            ):
                return ("num", f"-{operand[1]}")
            if op == "+" and isinstance(operand, tuple) and operand[0] == "num":
                return operand
            return ("unary", op, operand)
        return self._parse_postfix()

    def _parse_postfix(self) -> Any:
        node = self._parse_primary()
        while (tok := self.peek()) is not None:
            if tok.kind == "op" and tok.value == "::":
                self.take()
                self._consume_pg_type()
                # Postgres deparses literal/column coercions (e.g. ::text,
                # ::character varying, ::text[]) that Django's SQL omits.
                continue
            break
        return node

    def _consume_pg_type(self) -> None:
        # Optional schema prefix (e.g. pg_catalog.text)
        t0 = self.peek(0)
        t1 = self.peek(1)
        if (
            t0 is not None
            and t0.kind == "ident"
            and t1 is not None
            and t1.kind == "punct"
            and t1.value == "."
        ):
            self.take()
            self.take()

        matched_multi = False
        for seq in _MULTIWORD_PG_TYPES:
            if all(
                (t := self.peek(i)) is not None and t.is_kw(word)
                for i, word in enumerate(seq)
            ):
                for _ in seq:
                    self.take()
                matched_multi = True
                break
        if not matched_multi:
            tok = self.peek()
            if tok is None or tok.kind != "ident":
                raise _IndexDefParseError("Expected type name after ::")
            self.take()

        # Optional type modifier such as (50) or (10, 2)
        if self.match_punct("("):
            depth = 1
            while depth > 0:
                t = self.peek()
                if t is None:
                    raise _IndexDefParseError("Unterminated type modifier")
                self.take()
                if t.kind == "punct" and t.value == "(":
                    depth += 1
                elif t.kind == "punct" and t.value == ")":
                    depth -= 1

        # Optional array suffix []
        while self.match_punct("["):
            self.expect_punct("]")

    def _parse_primary(self) -> Any:
        tok = self.peek()
        if tok is None:
            raise _IndexDefParseError("Unexpected end of expression")

        if tok.kind == "punct" and tok.value == "(":
            self.take()
            expr = self.parse_expr()
            self.expect_punct(")")
            return expr

        if tok.kind == "str":
            self.take()
            return ("str", tok.value)

        if tok.kind == "num":
            self.take()
            return ("num", tok.value)

        if tok.is_kw("true"):
            self.take()
            return ("lit", "true")
        if tok.is_kw("false"):
            self.take()
            return ("lit", "false")
        if tok.is_kw("null"):
            self.take()
            return ("lit", "null")

        if tok.is_kw("array") and (
            (nxt := self.peek(1)) is not None
            and nxt.kind == "punct"
            and nxt.value == "["
        ):
            self.take()
            self.take()
            items = self._parse_expr_list("]")
            return ("array", tuple(items))

        if tok.is_kw("cast") and (
            (nxt := self.peek(1)) is not None
            and nxt.kind == "punct"
            and nxt.value == "("
        ):
            self.take()
            self.take()
            inner = self.parse_expr()
            if not self.match_kw("as"):
                raise _IndexDefParseError("Expected AS inside CAST")
            self._consume_pg_type()
            self.expect_punct(")")
            return inner

        if tok.kind == "ident":
            parts = [self.take()]
            while (
                (dot := self.peek()) is not None
                and dot.kind == "punct"
                and dot.value == "."
                and (nxt := self.peek(1)) is not None
                and nxt.kind == "ident"
            ):
                self.take()
                parts.append(self.take())
            if (
                (lp := self.peek()) is not None
                and lp.kind == "punct"
                and lp.value == "("
            ):
                self.take()
                args = self._parse_expr_list(")")
                func_parts = [_norm_ident(p) for p in parts]
                if len(func_parts) == 2 and func_parts[0] == "pg_catalog":
                    func_parts = [func_parts[1]]
                return ("call", ".".join(func_parts), tuple(args))
            ident_parts = [_norm_ident(p) for p in parts]
            if (
                len(ident_parts) == 2
                and self.table_name is not None
                and ident_parts[0] == self.table_name
            ):
                ident_parts = [ident_parts[1]]
            return ("id", ".".join(ident_parts))

        raise _IndexDefParseError(f"Unexpected token {tok!r} in expression")

    def _parse_expr_list(self, closing: str) -> list[Any]:
        items: list[Any] = []
        if self.match_punct(closing):
            return items
        while True:
            items.append(self.parse_expr())
            if self.match_punct(","):
                continue
            self.expect_punct(closing)
            return items


def _split_top_level_commas(tokens: list[_Token]) -> list[list[_Token]]:
    groups: list[list[_Token]] = []
    current: list[_Token] = []
    paren_depth = 0
    bracket_depth = 0
    for tok in tokens:
        if tok.kind == "punct":
            if tok.value == "(":
                paren_depth += 1
            elif tok.value == ")":
                paren_depth -= 1
            elif tok.value == "[":
                bracket_depth += 1
            elif tok.value == "]":
                bracket_depth -= 1
            elif tok.value == "," and paren_depth == 0 and bracket_depth == 0:
                if not current:
                    raise _IndexDefParseError("Empty comma-separated item")
                groups.append(current)
                current = []
                continue
        current.append(tok)
    if paren_depth != 0 or bracket_depth != 0:
        raise _IndexDefParseError("Unbalanced delimiters in clause")
    if current:
        groups.append(current)
    return groups


def _extract_paren_group(tokens: list[_Token], start: int) -> tuple[list[_Token], int]:
    if (
        start >= len(tokens)
        or tokens[start].kind != "punct"
        or tokens[start].value != "("
    ):
        raise _IndexDefParseError(f"Expected '(' at token {start}")
    depth = 0
    for idx in range(start, len(tokens)):
        tok = tokens[idx]
        if tok.kind == "punct" and tok.value == "(":
            depth += 1
        elif tok.kind == "punct" and tok.value == ")":
            depth -= 1
            if depth == 0:
                return tokens[start + 1 : idx], idx + 1
    raise _IndexDefParseError("Unterminated '(' group")


def _parse_key_item(
    tokens: list[_Token],
    *,
    method: str,
    table_name: str | None,
) -> _ParsedKeyItem:
    end = len(tokens)
    nulls: str | None = None
    direction: str | None = None
    opclass: str | None = None
    collation: str | None = None

    # Trailing NULLS FIRST / NULLS LAST
    if (
        end >= 2
        and tokens[end - 2].is_kw("nulls")
        and (tokens[end - 1].is_kw("first") or tokens[end - 1].is_kw("last"))
    ):
        nulls = tokens[end - 1].value.lower()
        end -= 2

    # Trailing ASC / DESC
    if end >= 1 and (tokens[end - 1].is_kw("asc") or tokens[end - 1].is_kw("desc")):
        direction = tokens[end - 1].value.lower()
        end -= 1

    # Optional trailing opclass (ident or schema.ident) when preceded by a full
    # column name or parenthesized expression.
    def _is_ident_boundary(idx: int) -> bool:
        if idx < 0:
            return False
        t = tokens[idx]
        return (t.kind == "punct" and t.value == ")") or t.kind == "ident"

    # Check schema.opclass first, then bare opclass
    if (
        end >= 4
        and tokens[end - 1].kind == "ident"
        and tokens[end - 2].kind == "punct"
        and tokens[end - 2].value == "."
        and tokens[end - 3].kind == "ident"
        and _is_ident_boundary(end - 4)
        and not (tokens[end - 4].kind == "ident" and tokens[end - 4].is_kw("collate"))
    ):
        schema_part = _norm_ident(tokens[end - 3])
        op_part = _norm_ident(tokens[end - 1])
        opclass = op_part if schema_part == "pg_catalog" else f"{schema_part}.{op_part}"
        end -= 3
    elif (
        end >= 2
        and tokens[end - 1].kind == "ident"
        and not tokens[end - 1].is_kw("null")
        and not tokens[end - 1].is_kw("true")
        and not tokens[end - 1].is_kw("false")
        and _is_ident_boundary(end - 2)
        and not (
            end >= 3
            and tokens[end - 2].kind == "punct"
            and tokens[end - 2].value == "."
        )
        and not (tokens[end - 2].kind == "ident" and tokens[end - 2].is_kw("collate"))
    ):
        # Verify the prefix before end - 1 is a valid complete expression
        # (and not e.g. `col1` followed by an operator).
        prefix = tokens[: end - 1]
        parser_check = _SqlExprParser(prefix, table_name=table_name)
        try:
            parser_check.parse_expr()
            if parser_check.pos == len(prefix):
                opclass = _norm_ident(tokens[end - 1])
                end -= 1
        except _IndexDefParseError:
            pass

    # Optional COLLATE <ident> or COLLATE schema.<ident>
    if (
        end >= 4
        and tokens[end - 4].is_kw("collate")
        and tokens[end - 3].kind == "ident"
        and tokens[end - 2].kind == "punct"
        and tokens[end - 2].value == "."
        and tokens[end - 1].kind == "ident"
    ):
        schema_part = _norm_ident(tokens[end - 3])
        coll_part = _norm_ident(tokens[end - 1])
        collation = (
            coll_part if schema_part == "pg_catalog" else f"{schema_part}.{coll_part}"
        )
        end -= 4
    elif (
        end >= 2
        and tokens[end - 2].is_kw("collate")
        and tokens[end - 1].kind == "ident"
    ):
        collation = _norm_ident(tokens[end - 1])
        end -= 2

    if end <= 0:
        raise _IndexDefParseError("Empty key expression in index definition")

    expr_tokens = tokens[:end]
    parser = _SqlExprParser(expr_tokens, table_name=table_name)
    expr = parser.parse_expr()
    if parser.pos != len(expr_tokens):
        raise _IndexDefParseError(
            f"Unconsumed tokens in key item: {expr_tokens[parser.pos :]!r}"
        )

    dir_norm: str | None
    nulls_norm: str | None
    if method == "btree":
        dir_norm = direction or "asc"
        nulls_norm = nulls or ("first" if dir_norm == "desc" else "last")
    else:
        dir_norm = direction
        nulls_norm = nulls

    return _ParsedKeyItem(
        expr=expr,
        collation=collation,
        opclass=opclass,
        direction=dir_norm,
        nulls=nulls_norm,
    )


def _norm_with_option_value(tokens: list[_Token]) -> str:
    if len(tokens) != 1:
        raise _IndexDefParseError(f"Unsupported WITH option value: {tokens!r}")
    tok = tokens[0]
    raw = tok.value.lower()
    if raw in ("on", "true"):
        return "true"
    if raw in ("off", "false"):
        return "false"
    return raw


def _parse_index_definition(
    sql: str,
    *,
    table_name: str | None = None,
) -> _ParsedIndexDef:
    tokens = _tokenize_sql(sql)
    while tokens and tokens[-1].kind == "punct" and tokens[-1].value == ";":
        tokens.pop()
    pos = 0
    n = len(tokens)

    def _is_kw(idx: int, kw: str) -> bool:
        return idx < n and tokens[idx].is_kw(kw)

    if not _is_kw(pos, "create"):
        raise _IndexDefParseError("Index definition does not start with CREATE")
    pos += 1

    unique = False
    if _is_kw(pos, "unique"):
        unique = True
        pos += 1

    if not _is_kw(pos, "index"):
        raise _IndexDefParseError("Expected INDEX keyword")
    pos += 1

    if _is_kw(pos, "concurrently"):
        pos += 1
    if _is_kw(pos, "if") and _is_kw(pos + 1, "not") and _is_kw(pos + 2, "exists"):
        pos += 3

    # Optional index name before ON
    if not _is_kw(pos, "on"):
        if pos >= n or tokens[pos].kind != "ident":
            raise _IndexDefParseError("Expected index name")
        pos += 1
    if not _is_kw(pos, "on"):
        raise _IndexDefParseError("Expected ON keyword")
    pos += 1

    if _is_kw(pos, "only"):
        pos += 1

    # Table name (optionally schema-qualified)
    if pos >= n or tokens[pos].kind != "ident":
        raise _IndexDefParseError("Expected table name")
    tbl_tok = tokens[pos]
    pos += 1
    if (
        pos + 1 < n
        and tokens[pos].kind == "punct"
        and tokens[pos].value == "."
        and tokens[pos + 1].kind == "ident"
    ):
        tbl_tok = tokens[pos + 1]
        pos += 2
    effective_table = table_name or _norm_ident(tbl_tok)

    method = "btree"
    if _is_kw(pos, "using"):
        pos += 1
        if pos >= n or tokens[pos].kind != "ident":
            raise _IndexDefParseError("Expected access method after USING")
        method = _norm_ident(tokens[pos])
        pos += 1

    key_group, pos = _extract_paren_group(tokens, pos)
    key_chunks = _split_top_level_commas(key_group)
    if not key_chunks:
        raise _IndexDefParseError("Index definition has no key items")
    keys = tuple(
        _parse_key_item(chunk, method=method, table_name=effective_table)
        for chunk in key_chunks
    )

    include: tuple[str, ...] = ()
    nulls_not_distinct = False
    options: set[tuple[str, str]] = set()
    predicate: Any = None

    while pos < n:
        if _is_kw(pos, "include"):
            pos += 1
            inc_group, pos = _extract_paren_group(tokens, pos)
            inc_chunks = _split_top_level_commas(inc_group)
            inc_cols: list[str] = []
            for chunk in inc_chunks:
                if len(chunk) != 1 or chunk[0].kind != "ident":
                    raise _IndexDefParseError(f"Unsupported INCLUDE item: {chunk!r}")
                inc_cols.append(_norm_ident(chunk[0]))
            include = tuple(inc_cols)
            continue

        if _is_kw(pos, "nulls"):
            pos += 1
            if _is_kw(pos, "not"):
                pos += 1
                if not _is_kw(pos, "distinct"):
                    raise _IndexDefParseError("Expected DISTINCT after NULLS NOT")
                pos += 1
                nulls_not_distinct = True
                continue
            if _is_kw(pos, "distinct"):
                pos += 1
                nulls_not_distinct = False
                continue
            raise _IndexDefParseError("Expected [NOT] DISTINCT after NULLS")

        if _is_kw(pos, "with"):
            pos += 1
            with_group, pos = _extract_paren_group(tokens, pos)
            for chunk in _split_top_level_commas(with_group):
                if (
                    len(chunk) < 3
                    or chunk[0].kind != "ident"
                    or chunk[1].kind != "op"
                    or chunk[1].value != "="
                ):
                    raise _IndexDefParseError(f"Unsupported WITH option: {chunk!r}")
                options.add((_norm_ident(chunk[0]), _norm_with_option_value(chunk[2:])))
            continue

        if _is_kw(pos, "tablespace"):
            pos += 1
            if pos >= n or tokens[pos].kind != "ident":
                raise _IndexDefParseError("Expected tablespace name")
            pos += 1
            continue

        if _is_kw(pos, "where"):
            pos += 1
            pred_tokens = tokens[pos:]
            if not pred_tokens:
                raise _IndexDefParseError("Empty WHERE clause")
            parser = _SqlExprParser(pred_tokens, table_name=effective_table)
            predicate = parser.parse_expr()
            if parser.pos != len(pred_tokens):
                raise _IndexDefParseError(
                    f"Unconsumed WHERE tokens: {pred_tokens[parser.pos :]!r}"
                )
            pos = n
            break

        raise _IndexDefParseError(f"Unexpected clause token {tokens[pos]!r}")

    return _ParsedIndexDef(
        unique=unique,
        method=method,
        keys=keys,
        include=include,
        nulls_not_distinct=nulls_not_distinct,
        options=frozenset(options),
        predicate=predicate,
    )


def _index_definitions_match(
    existing: ExistingIndexInfo,
    expected_sql: str,
    *,
    table_name: str | None = None,
) -> bool:
    """Return True only when ``existing`` matches ``expected_sql`` unambiguously.

    Fails closed (returns False) if either definition cannot be parsed.
    """
    try:
        actual = _parse_index_definition(existing.indexdef, table_name=table_name)
        expected = _parse_index_definition(expected_sql, table_name=table_name)
    except _IndexDefParseError:
        logger.warning(
            "Unable to parse index definition for comparison (existing=%r, expected=%r)",
            existing.indexdef,
            expected_sql,
            exc_info=True,
        )
        return False

    # Cross-check catalog metadata directly in addition to parsed SQL.
    if actual.unique != existing.is_unique:
        return False
    if actual.method != existing.access_method:
        return False
    if len(actual.keys) != existing.num_key_atts:
        return False
    if len(actual.keys) + len(actual.include) != existing.num_atts:
        return False

    return actual == expected


def _ensure_not_in_transaction(operation: Any, schema_editor: Any) -> None:
    checker = getattr(operation, "_ensure_not_in_transaction", None)
    if checker is not None:
        checker(schema_editor)


def _wrap_add_concurrent(original: Any, *, is_remove_reverse: bool = False) -> Any:
    @wraps(original)
    def run(
        self: Any,
        app_label: str,
        schema_editor: Any,
        from_state: Any,
        to_state: Any,
    ) -> Any:
        conn = schema_editor.connection
        model = to_state.apps.get_model(app_label, self.model_name)
        if (
            conn.vendor != "postgresql"
            or getattr(schema_editor, "collect_sql", False)
            or not self.allow_migrate_model(conn.alias, model)
        ):
            return original(self, app_label, schema_editor, from_state, to_state)

        _ensure_not_in_transaction(self, schema_editor)

        if is_remove_reverse:
            to_model_state = to_state.models[app_label, self.model_name_lower]
            index = to_model_state.get_index_by_name(self.name)
        else:
            index = self.index

        index_name = getattr(index, "name", "") or ""
        if not index_name:
            with _without_timeouts(conn):
                return original(self, app_label, schema_editor, from_state, to_state)

        table_name = model._meta.db_table
        _, bare_table = _split_table_name(table_name)
        existing = _inspect_index(conn, table_name=table_name, index_name=index_name)

        if existing is not None:
            if existing.is_usable:
                expected_sql = str(
                    index.create_sql(model, schema_editor, concurrently=False)
                )
                if _index_definitions_match(
                    existing, expected_sql, table_name=bare_table
                ):
                    logger.info(
                        "Keeping existing valid index %s on %s.%s",
                        index_name,
                        existing.schema_name,
                        bare_table,
                    )
                    return None
                raise RuntimeError(
                    f"Existing valid index {index_name!r} on table "
                    f"{existing.schema_name}.{bare_table} does not match the "
                    f"expected migration index definition "
                    f"(existing: {existing.indexdef}; expected: {expected_sql}). "
                    "Inspect and resolve the index manually before re-running migrate."
                )

            with _without_timeouts(conn):
                logger.warning(
                    "Removing invalid concurrent index %s on %s.%s before rebuilding",
                    index_name,
                    existing.schema_name,
                    bare_table,
                )
                schema_editor.remove_index(model, index, concurrently=True)
                return original(self, app_label, schema_editor, from_state, to_state)

        with _without_timeouts(conn):
            return original(self, app_label, schema_editor, from_state, to_state)

    setattr(run, _MARK, True)
    return run


def _wrap_remove_concurrent(original: Any, *, is_add_reverse: bool = False) -> Any:
    @wraps(original)
    def run(
        self: Any,
        app_label: str,
        schema_editor: Any,
        from_state: Any,
        to_state: Any,
    ) -> Any:
        conn = schema_editor.connection
        model = from_state.apps.get_model(app_label, self.model_name)
        if (
            conn.vendor != "postgresql"
            or getattr(schema_editor, "collect_sql", False)
            or not self.allow_migrate_model(conn.alias, model)
        ):
            return original(self, app_label, schema_editor, from_state, to_state)

        _ensure_not_in_transaction(self, schema_editor)

        index_name = (
            getattr(self.index, "name", "") if is_add_reverse else self.name
        ) or ""
        if index_name:
            table_name = model._meta.db_table
            existing = _inspect_index(
                conn, table_name=table_name, index_name=index_name
            )
            if existing is None:
                logger.info(
                    "Index %s on %s is already absent; skipping concurrent removal",
                    index_name,
                    table_name,
                )
                return None

        with _without_timeouts(conn):
            return original(self, app_label, schema_editor, from_state, to_state)

    setattr(run, _MARK, True)
    return run


def install_resumable_concurrent_indexes() -> bool:
    """Wrap Django's PostgreSQL concurrent index operations once (idempotent)."""
    from django.contrib.postgres.operations import (
        AddIndexConcurrently,
        RemoveIndexConcurrently,
    )

    add_targets: tuple[tuple[type[Any], str, bool], ...] = (
        (AddIndexConcurrently, "database_forwards", False),
        (RemoveIndexConcurrently, "database_backwards", True),
    )
    remove_targets: tuple[tuple[type[Any], str, bool], ...] = (
        (AddIndexConcurrently, "database_backwards", True),
        (RemoveIndexConcurrently, "database_forwards", False),
    )
    with _LOCK:
        for owner, name, is_remove_reverse in add_targets:
            current = getattr(owner, name)
            if not getattr(current, _MARK, False):
                setattr(
                    owner,
                    name,
                    _wrap_add_concurrent(current, is_remove_reverse=is_remove_reverse),
                )
        for owner, name, is_add_reverse in remove_targets:
            current = getattr(owner, name)
            if not getattr(current, _MARK, False):
                setattr(
                    owner,
                    name,
                    _wrap_remove_concurrent(current, is_add_reverse=is_add_reverse),
                )
    return True
