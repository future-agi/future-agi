"""Value-free fingerprints of SQL text for log lines.

A log line about a query carries the fingerprint, the table names and the
statement kind instead of the SQL text. String and number literals are
replaced, comments and whitespace are collapsed, and IN-lists or arrays of
any length reduce to one shape, so the same query shape gives the same digest
whatever values it was run with. Named placeholders (``%(name)s`` and
``{name:Type}``) and quoted identifiers are kept. No Django import, so any
layer can use it.
"""

import hashlib
import re
from typing import NamedTuple


class SqlFingerprint(NamedTuple):
    digest: str
    tables: tuple[str, ...]
    kind: str


# One pass, so whichever token starts first wins: a quote inside a comment or
# a comment marker inside a string is never misread. An unterminated string or
# comment consumes the rest of the text, so nothing after it is kept.
_TOKEN = re.compile(
    r"""
    (?P<str>'(?:[^'\\]|\\.?|'')*(?:'|\Z))
    | (?P<ident>"(?:[^"\\]|\\.|"")*"|`(?:[^`\\]|\\.|``)*`)
    | (?P<tail>["`].*)
    | (?P<lc>--[^\n]*)
    | (?P<bc>/\*.*?(?:\*/|\Z))
    | (?P<ph>%\([A-Za-z_]\w*\)s|\{[A-Za-z_]\w*:[^{}]+\})
    | (?P<num>
        (?<![\w.])
        (?:0[xX][0-9a-fA-F]+|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+)
        (?!\w)
      )
    | (?P<ws>\s+)
    """,
    re.X | re.S,
)
_LIST = re.compile(r"([(\[])\s*\?(?:\s*,\s*\?)*\s*([)\]])")
_NAME = r"(?:`[^`]+`|\"[^\"]+\"|[A-Za-z_]\w*)"
_TABLE = re.compile(
    r"\b(?:FROM|JOIN|INTO|TABLE|UPDATE)\s+"
    r"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    rf"({_NAME}(?:\.{_NAME})?)",
    re.I,
)
_KINDS = frozenset(
    {
        "SELECT",
        "WITH",
        "INSERT",
        "ALTER",
        "CREATE",
        "DROP",
        "OPTIMIZE",
        "SYSTEM",
        "SHOW",
        "DESCRIBE",
        "EXPLAIN",
        "TRUNCATE",
        "RENAME",
        "KILL",
        "SET",
        "DELETE",
        # TrajectDB maintenance and ATQL statements.
        "ANALYZE",
        "APPLY",
        "CLUSTER",
        "DIFF",
        "PURGE",
        "VACUUM",
    }
)
_MAX_TABLES = 10
_MAX_TABLE_NAME = 64
UNAVAILABLE = SqlFingerprint("unavailable", (), "OTHER")


def _replace_token(match: re.Match[str]) -> str:
    kind = match.lastgroup
    if kind in ("str", "num", "tail"):
        return "?"
    if kind in ("lc", "bc", "ws"):
        return " "
    return match.group(0)


def normalize_sql(query: str) -> str:
    """The query with literals replaced and whitespace collapsed."""
    text = " ".join(_TOKEN.sub(_replace_token, query).split())
    return _LIST.sub(r"\1?...\2", text)


def sql_fingerprint(query: object) -> SqlFingerprint:
    """Digest, table names and statement kind of ``query``.

    Never raises: the logging path must not break a query.
    """
    try:
        if not isinstance(query, str):
            return UNAVAILABLE
        normalized = normalize_sql(query)
        names = {name[:_MAX_TABLE_NAME] for name in _TABLE.findall(normalized)}
        words = normalized.split(None, 1)
        head = words[0].upper() if words else ""
        digest = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
        return SqlFingerprint(
            digest=digest[:16],
            tables=tuple(sorted(names))[:_MAX_TABLES],
            kind=head if head in _KINDS else "OTHER",
        )
    except Exception:  # noqa: BLE001 - logging must never break a query
        return UNAVAILABLE


def query_log_fields(query: object) -> dict:
    """Structured log fields that describe ``query`` without its text."""
    fingerprint = sql_fingerprint(query)
    return {
        "query_fingerprint": fingerprint.digest,
        "query_tables": list(fingerprint.tables),
        "query_kind": fingerprint.kind,
    }


def error_log_fields(error: BaseException) -> dict:
    """Structured log fields for a driver error without its message text.

    Server error text often repeats the statement or the bound values.
    """
    code = getattr(error, "code", None)
    return {
        "error_type": type(error).__name__,
        "error_code": code if isinstance(code, int) else None,
    }
