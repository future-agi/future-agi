"""Regression guard: no new TTL DELETE and no new ClickHouse hard-delete code.

Owner ruling (ch-opt): soft delete only. Customer data is never removed by a
table TTL or by a hard-delete statement. This test fails on any NEW occurrence of:

* a table or column ``TTL`` rule whose action is ``DELETE`` or that names no
  action (``DELETE`` is the default) in a v2 schema file or a Python DDL string;
* ``ttl_only_drop_parts = 1`` in the same places;
* ``ALTER TABLE <t> [ON CLUSTER c] DELETE``, lightweight ``DELETE FROM [db.]t
  [ON CLUSTER c] [IN PARTITION p]`` (any letter case, templated and f-string
  tables included), ``DROP PARTITION`` / ``DROP PART`` / ``DETACH PARTITION``
  and ``APPLY DELETED MASK`` in non-test Python (docstrings excluded), SQL
  (anywhere under ``futureagi/``), Go (``fi-collector/``), shell scripts
  (``*.sh`` anywhere in the repository) and YAML / Helm files under ``deploy/``,
  beyond the per-occurrence allowlist below. The same shell and deploy files are
  scanned for TTL DELETE and ``ttl_only_drop_parts = 1``.

The mutation allowlist is per occurrence: each grandfathered file lists how many
statements of each kind it may hold, so a NEW delete inside a grandfathered file
fails too. Test files (``tests``/``test``/``testdata`` directories, ``test_*.py``,
``*_test.py``, ``*_test.go``, ``conftest.py``) are the only exclusion.

The v2 schema files 002-016 are hash-tracked by ``apply_schema`` (an edit makes
every cluster report drift and exit 2), so their old TTL clauses cannot be edited
out. They are grandfathered by name below. ``020_remove_ttls.sql`` removes those
TTLs on clusters where it ran. New schema files must stay clean.

Allowlist entries carry a reason. GRANDFATHERED means "present before this guard
and not yet ruled on by the owner": it blocks nothing new but is not an approval.

This file lives under ``tracer/tests/`` on purpose: that directory is an exact
reviewed test exclusion in ``deploy/update/clickhouse-sources.json``, and this
module quotes the very statements the update-safety source scan looks for.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

FUTUREAGI = Path(__file__).resolve().parents[2]
REPO_ROOT = FUTUREAGI.parent
COLLECTOR = REPO_ROOT / "fi-collector"
SCHEMA_DIR = FUTUREAGI / "tracer" / "services" / "clickhouse" / "v2" / "schema"
SCHEMA_REL_PREFIX = "futureagi/tracer/services/clickhouse/v2/schema/"

# --------------------------------------------------------------------------
# Allowlists
# --------------------------------------------------------------------------

# Hash-frozen schema files that still declare a TTL clause. Editing them breaks
# apply_schema hash tracking, so the clauses stay; 020_remove_ttls.sql removes
# them on live clusters.
FROZEN_TTL_FILES = {
    "002_spans_v2.sql": (
        "hash-frozen; spans TTL 7 DAY TO VOLUME + 90 DAY DELETE and "
        "ttl_only_drop_parts = 1; removed by 020 (spans REMOVE TTL)"
    ),
    "003_dead_letter.sql": (
        "hash-frozen; dead-letter TTL 30 DAY DELETE is on the owner KEEP list "
        "(self-cleaning triage table, no customer data)"
    ),
    "008_per_session_rollup.sql": "hash-frozen; derived rollup TTL; removed by 020",
    "009_per_eval_rollup.sql": "hash-frozen; derived rollup TTL; removed by 020",
    "010_hourly_downsample.sql": (
        "hash-frozen; derived rollup TTL; removed by 020. Its header comment "
        "(lines 33-34) proposes MODIFY TTL ... 7 DAY DELETE on spans. That is a "
        "rejected plan under the soft-delete-only ruling and must NOT be run. "
        "The comment is not edited because any edit changes the file sha256 and "
        "trips apply_schema drift detection (exit 2) on every cluster"
    ),
    "012_trace_name_and_count_rollup.sql": (
        "hash-frozen; derived rollup TTL; removed by 020"
    ),
    "016_span_user_rollup.sql": "hash-frozen; derived rollup TTL; removed by 020",
}

FROZEN_TTL_ONLY_DROP_PARTS_FILES = {
    "002_spans_v2.sql": "hash-frozen; the TTL it would act on is removed by 020",
}

# Python files whose DDL carries ttl_only_drop_parts = 1 (path from the repo root).
PY_TTL_ONLY_DROP_PARTS_ALLOWLIST = {
    "futureagi/model_hub/services/legacy_ch_tables.py": (
        "GRANDFATHERED: legacy table DDL sets ttl_only_drop_parts = 1 but declares "
        "no TTL, so nothing is dropped"
    ),
}

# Owner exception cos-1202-erasure-exempt: customer-requested erasure keeps
# hard-deleting. These files are exempt from the occurrence count entirely
# (paths from the repo root).
ERASURE_EXEMPT_FILES = {
    "futureagi/tracer/services/derived_metrics/snapshots.py": (
        "ERASURE EXEMPT (cos-1202-erasure-exempt): derived-metric snapshot purge"
    ),
    "futureagi/tracer/services/derived_metrics/erasure.py": (
        "ERASURE EXEMPT (cos-1202-erasure-exempt): derived-metric erasure; it "
        "deletes through snapshots.py and the retention helpers"
    ),
}

_ALTER_DELETE = "ALTER TABLE ... DELETE"
_DELETE_FROM = "DELETE FROM"
_APPLY_MASK = "APPLY DELETED MASK"

# Grandfathered hard-delete statements, per occurrence: path from the repo root
# -> ({statement kind: exact count}, reason). A new delete inside one of these
# files raises the count and fails; removing one also fails until the entry is
# lowered. Test files are exempt by location, see _is_test_file.
MUTATION_ALLOWLIST = {
    # Owner KEEP list, accepted as is.
    "futureagi/tracer/services/derived_metrics/history_gc.py": (
        {_APPLY_MASK: 1},
        "KEEP: history GC, APPLY DELETED MASK on derived-metric tables",
    ),
    "futureagi/tracer/queries/scan_clustering.py": (
        {_ALTER_DELETE: 1},
        "KEEP: scan_clustering centroids refresh",
    ),
    # Present before the guard, not on the owner's lists. Pending owner review.
    "futureagi/tracer/management/commands/ch25_doctor.py": (
        {_ALTER_DELETE: 1},
        "GRANDFATHERED: clears backfill_checkpoints rows (operational state)",
    ),
    "futureagi/tracer/services/derived_metrics/refresh.py": (
        {_DELETE_FROM: 1, _ALTER_DELETE: 1},
        "GRANDFATHERED: derived-metric refresh replaces its own derived rows",
    ),
    "futureagi/tracer/services/derived_metrics/retention.py": (
        {_ALTER_DELETE: 1},
        "GRANDFATHERED: derived-metric retention and privacy cleanup",
    ),
    "futureagi/tracer/services/derived_metrics/compaction_ranges.py": (
        {_ALTER_DELETE: 1},
        "GRANDFATHERED: derived-metric compaction range cleanup",
    ),
    "futureagi/agentic_eval/core/embeddings/embedding_manager.py": (
        {_ALTER_DELETE: 1},
        "GRANDFATHERED: knowledge-base chunk delete (customer data); to move to "
        "the existing soft_delete_vectors path (plan batch B4)",
    ),
    # Not ClickHouse: PostgreSQL DELETE FROM.
    "futureagi/tracer/services/clickhouse/oss_outbox_cdc.py": (
        {_DELETE_FROM: 2},
        "PostgreSQL: deletes delivered outbox and dead-letter scratch rows",
    ),
    "futureagi/tracer/services/instant_eval_answers.py": (
        {_DELETE_FROM: 1},
        "PostgreSQL: DELETE ... USING on the eval answer table",
    ),
}

# EE sources (the separate future-agi/ee repository, checked out at
# futureagi/ee/cloud in CI only). They are changed and reviewed in that
# repository, so these are ceilings ({statement kind: at most n}), not exact
# counts: removing a delete there must not break this repository's CI, while a
# new one still fails. Checked only when futureagi/ee/cloud is present.
EE_CLOUD_PREFIX = "futureagi/ee/cloud/"
EE_MUTATION_CEILINGS = {
    "futureagi/ee/cloud/internal/scripts/agentcc_rollback_0024_0025.sql": (
        {_DELETE_FROM: 1},
        "PostgreSQL: manual rollback script deletes django_migrations "
        "bookkeeping rows only; no data table",
    ),
    "futureagi/ee/cloud/tasks/retention.py": (
        {_DELETE_FROM: 1},
        "TEMPORARY (conflicts with the soft-delete ruling): PostgreSQL batched "
        "delete in hard_delete_expired_data. future-agi/ee#287 turns it into a "
        "no-op; once it lands this ceiling drops to 0 in a follow-up",
    ),
}

# --------------------------------------------------------------------------
# Scanner
# --------------------------------------------------------------------------

_SKIP_DIRS = {".git", ".venv", ".uv-cache", "node_modules", "__pycache__"}
# The ``*.sh`` walk covers the whole repository, so it also skips the common
# vendored, virtualenv and build output directories (third-party scripts are not
# ours to allowlist). The Python, SQL and Go walks stay on ``_SKIP_DIRS`` only.
_SH_SKIP_DIRS = _SKIP_DIRS | {
    "venv",
    "env",
    "site-packages",
    "dist",
    "build",
    "vendor",
    "third_party",
}

_TTL_WORD = re.compile(r"\bTTL\b", re.IGNORECASE)
_CLAUSE_END = re.compile(
    r"\b(?:SETTINGS|COMMENT|PRIMARY\s+KEY|ORDER\s+BY|PARTITION\s+BY|SAMPLE\s+BY)\b"
    r"|;|'''",
    re.IGNORECASE,
)
_NON_DELETE_ACTION = re.compile(
    r"\b(?:TO\s+DISK|TO\s+VOLUME|RECOMPRESS|GROUP\s+BY)\b", re.IGNORECASE
)
_DELETE_WORD = re.compile(r"\bDELETE\b", re.IGNORECASE)
_INTERVAL = re.compile(r"INTERVAL|toInterval", re.IGNORECASE)
_TTL_ONLY_DROP_PARTS = re.compile(r"\bttl_only_drop_parts\s*=\s*1\b", re.IGNORECASE)

# Lightweight delete, any letter case: ``DELETE FROM [db.]t [ON CLUSTER c]
# [IN PARTITION p] WHERE ...``, a templated ``DELETE FROM {table} {where_clause}``,
# an f-string table or a table followed by a closing quote or parenthesis.
# The table is any whitespace-free token, so the match does not depend on what
# follows it, except for English prose: the token must not be a determiner or
# pronoun ("delete from the cache"), must not be followed by a prose word
# ("delete from t and ..."), and ``on`` / ``in`` after it must introduce
# ``ON CLUSTER`` / ``IN PARTITION`` ("delete from cache on startup" is prose).
# Prose that this still catches is a failure on purpose: allowlist it with its
# exact count or reword it. Docstrings are removed before matching.
_PROSE_FIRST = (
    r"the|an|this|that|these|those|it|its|each|every|any|all|one|your|our|their"
    r"|his|her|my|which|whom|whose|another|some|such|other|both|either|neither"
    r"|same|there|here|them|him|us|you|me"
)
# A token that holds a schema qualifier (``the.t``), a template brace, a quote or
# a backtick is a table name even when it starts with a prose word.
_TABLE_CHARS = r"""(?:\.\w|[{'"`])"""
_PROSE_AFTER = (
    r"the|an|is|are|was|were|and|or|if|when|to|of|for|that|which|it|so|but|will"
    r"|should|must|can|before|after|then|because|while|with|by|not|do|does|did"
    r"|has|have|from|at"
)
_DELETE_FROM_RE = re.compile(
    r"\bDELETE\s+FROM\s+"
    rf"(?!(?:{_PROSE_FIRST})\b(?!\S*{_TABLE_CHARS}))"
    r"\S+(?=\s|\Z)"
    rf"(?!\s+(?:{_PROSE_AFTER})\b)"
    r"(?!\s+(?:ON|IN)\s+(?!CLUSTER\b|PARTITION\b)\w)",
    re.IGNORECASE,
)

_MUTATIONS = {
    # ALTER TABLE <t> [ON CLUSTER c] DELETE ...; <t> is any whitespace-free token
    # (``db.t``, ``{db}.{t}``, ``{x['t']}``); quotes, ``f`` and parentheses of
    # string concatenation may sit between the parts.
    _ALTER_DELETE: re.compile(
        r"""\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?[^\s;]+"""
        r"""(?:[\s"'f()]*ON\s+CLUSTER\s+[^\s;]+)?[\s"'f()]*DELETE\b""",
        re.IGNORECASE,
    ),
    _DELETE_FROM: _DELETE_FROM_RE,
    "DROP/DETACH PARTITION": re.compile(
        r"\b(?:DROP|DETACH)\s+(?:PARTITION|PART)\b", re.IGNORECASE
    ),
    "APPLY DELETED MASK": re.compile(r"\bAPPLY\s+DELETED\s+MASK\b", re.IGNORECASE),
}


def _strip_sql_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", "", text)


def _strip_py_comment_lines(text: str) -> str:
    return re.sub(r"(?m)^[ \t]*#.*$", "", text)


_TRIPLE_QUOTE = re.compile(r'"""|\'\'\'')
_DEF_LINE = re.compile(r"[ \t]*(?:(?:async[ \t]+)?def|class)\b[^\n]*:[ \t]*")
_DEF_START = re.compile(r"[ \t]*(?:async[ \t]+)?(?:def|class)\b")
_CLOSING_LINE = re.compile(r"[ \t]*\)[^\n]*:[ \t]*")


def _ends_open_signature(lines: list[str]) -> bool:
    """True when ``lines[-1]`` (``) -> T:`` style) closes a ``def`` / ``class``
    signature that the lines before it left open. The nearest ``def`` / ``class``
    line is followed forward; once its parentheses balance, the signature is
    done and a later ``):`` belongs to something else (``if f(\\n):``)."""
    if not _CLOSING_LINE.fullmatch(lines[-1]):
        return False
    start = None
    for idx in range(len(lines) - 2, max(-1, len(lines) - 202), -1):
        if _DEF_START.match(lines[idx]):
            start = idx
            break
    if start is None:
        return False
    depth = 0
    for line in lines[start:-1]:
        depth += line.count("(") - line.count(")")
        if depth <= 0:
            return False
    return True


def _strip_py_docstrings(text: str) -> str:
    """Remove docstrings: a triple-quoted string that opens at the start of a
    line and is the first statement of the file or follows a ``def`` / ``class``
    header. Triple-quoted strings that are assigned, passed or returned (DDL and
    SQL text) are kept. Run after ``_strip_py_comment_lines``."""
    out: list[str] = []
    pos = 0
    i = 0
    while True:
        opener = _TRIPLE_QUOTE.search(text, i)
        if not opener:
            break
        close = text.find(opener.group(), opener.end())
        if close < 0:
            break
        end = close + 3
        line_start = text.rfind("\n", 0, opener.start()) + 1
        before = text[:line_start]
        header_lines = before.rstrip().split("\n")
        last_line = header_lines[-1]
        if re.fullmatch(r"[ \t]*[rRuU]?", text[line_start : opener.start()]) and (
            not before.strip()
            or _DEF_LINE.fullmatch(last_line)
            or _ends_open_signature(header_lines)
        ):
            out.append(text[pos : opener.start()])
            pos = end
        i = end
    out.append(text[pos:])
    return "".join(out)


def _strip_py(text: str) -> str:
    return _strip_py_docstrings(_strip_py_comment_lines(text))


def _strip_go_comment_lines(text: str) -> str:
    return re.sub(r"(?m)^[ \t]*//.*$", "", text)


def _clause(
    text: str, start: int, *, python: bool, go: bool = False, limit: int = 600
) -> str:
    """The text of one TTL clause: up to the next top-level SETTINGS-like
    keyword, a semicolon, an unmatched closing parenthesis or, in Python or Go
    source, a double quote (and a backtick in Go raw strings)."""
    stops = '"`' if go else '"'
    depth = 0
    end = min(len(text), start + limit)
    i = start
    while i < end:
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0:
            if python and ch in stops:
                break
            if _CLAUSE_END.match(text, i):
                break
        i += 1
    return text[start:i]


def _offending_rules(clause: str) -> list[str]:
    """TTL rules that delete: an explicit DELETE, or no action at all."""
    rules: list[str] = []
    current: list[str] = []
    depth = 0
    for ch in clause:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            rules.append("".join(current))
            current = []
        else:
            current.append(ch)
    rules.append("".join(current))
    found = []
    for rule in rules:
        rule = " ".join(rule.split())
        if not rule:
            continue
        if _DELETE_WORD.search(rule) or not _NON_DELETE_ACTION.search(rule):
            found.append(rule)
    return found


def ttl_delete_rules(text: str, *, python: bool = False, go: bool = False) -> list[str]:
    """Every TTL rule in ``text`` (comments already stripped) that deletes.

    In Python or Go source a TTL clause is only counted when it carries an
    interval, so prose such as "cache TTL" is ignored."""
    python = python or go
    found: list[str] = []
    for match in _TTL_WORD.finditer(text):
        clause = _clause(text, match.end(), python=python, go=go)
        if python and not _INTERVAL.search(clause):
            continue
        found.extend(_offending_rules(clause))
    return found


def mutation_counts(text: str) -> dict[str, int]:
    """How many hard-delete statements of each kind ``text`` holds (comments
    stripped). Kinds with no occurrence are left out."""
    counts = {kind: len(pattern.findall(text)) for kind, pattern in _MUTATIONS.items()}
    return {kind: n for kind, n in counts.items() if n}


def mutation_kinds(text: str) -> list[str]:
    """Which hard-delete statement kinds appear in ``text`` (comments stripped)."""
    return list(mutation_counts(text))


def _is_test_file(rel: Path) -> bool:
    name = rel.name
    return (
        bool({"tests", "test", "testdata"} & set(rel.parts[:-1]))
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go"))
        or name == "conftest.py"
    )


def _walk_sources(
    base: Path, suffix: str, strip, skip_dirs=_SKIP_DIRS
) -> dict[str, str]:
    """Non-test files under ``base`` with ``suffix``, comments stripped, keyed by
    posix path from the repo root."""
    out: dict[str, str] = {}
    if not base.is_dir():
        return out
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for name in files:
            if not name.endswith(suffix):
                continue
            path = Path(root) / name
            rel = path.relative_to(REPO_ROOT)
            if _is_test_file(rel):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            out[rel.as_posix()] = strip(text)
    return out


def _python_sources() -> dict[str, str]:
    """Non-test Python files under futureagi/, keyed by path from the repo root."""
    return _walk_sources(FUTUREAGI, ".py", _strip_py)


def _sql_sources() -> dict[str, str]:
    """Non-test SQL files anywhere under futureagi/ (v2 schema included)."""
    return _walk_sources(FUTUREAGI, ".sql", _strip_sql_comments)


def _go_sources() -> dict[str, str]:
    """Non-test Go files of the fi-collector."""
    return _walk_sources(COLLECTOR, ".go", _strip_go_comment_lines)


def _ops_sources() -> dict[str, str]:
    """Non-test shell scripts anywhere in the repository and the YAML / Helm
    template files under ``deploy/``, full-line ``#`` comments stripped."""
    out = _walk_sources(REPO_ROOT, ".sh", _strip_py_comment_lines, _SH_SKIP_DIRS)
    for suffix in (".yaml", ".yml", ".tpl"):
        out.update(_walk_sources(REPO_ROOT / "deploy", suffix, _strip_py_comment_lines))
    return out


def _schema_sources() -> dict[str, str]:
    return {
        p.name: _strip_sql_comments(p.read_text(encoding="utf-8"))
        for p in sorted(SCHEMA_DIR.glob("*.sql"))
        if not p.name.startswith("_")
    }


# --------------------------------------------------------------------------
# The scanner itself
# --------------------------------------------------------------------------


def test_scanner_flags_delete_and_actionless_ttl():
    delete = "TTL toDateTime(t) + INTERVAL 90 DAY DELETE\nSETTINGS a = 1"
    default = "TTL toDateTime(t) + INTERVAL 90 DAY\nSETTINGS a = 1"
    mixed = (
        "TTL toDateTime(t) + INTERVAL 7 DAY TO VOLUME 'cold',\n"
        "    toDateTime(t) + INTERVAL 90 DAY DELETE\nSETTINGS a = 1"
    )
    assert ttl_delete_rules(delete)
    assert ttl_delete_rules(default)
    assert len(ttl_delete_rules(mixed)) == 1


def test_scanner_ignores_moves_removals_and_prose():
    move = "TTL toDateTime(t) + INTERVAL 7 DAY TO VOLUME 'cold' SETTINGS a = 1"
    assert ttl_delete_rules(move) == []
    assert ttl_delete_rules("ALTER TABLE spans REMOVE TTL;") == []
    commented = _strip_sql_comments("-- TTL 30 DAY DELETE\nSELECT 1")
    assert ttl_delete_rules(commented) == []
    assert ttl_delete_rules("the cache TTL is five minutes", python=True) == []


def test_scanner_reads_python_ddl_strings():
    head = 'ddl = """\n  CREATE TABLE t (a Int8)\n  TTL a + INTERVAL 1 DAY'
    assert ttl_delete_rules(head + ' DELETE\n"""', python=True)
    assert ttl_delete_rules(head + '\n"""', python=True)


def test_scanner_flags_mutation_statements():
    assert mutation_kinds("ALTER TABLE t DELETE WHERE x = 1")
    assert mutation_kinds('f"ALTER TABLE {name}\n            DELETE WHERE x = 1"')
    assert mutation_kinds("DELETE FROM t WHERE x = 1")
    assert mutation_kinds("delete from t where x = 1")
    assert mutation_kinds("Delete From t\n WHERE x = 1")
    assert mutation_kinds('client.execute("delete from spans")')
    assert mutation_kinds("DELETE FROM tracer_x a USING tracer_y b WHERE a.id=b.id")
    assert mutation_kinds("alter table t delete where x = 1")
    assert mutation_kinds("ALTER TABLE t DROP PARTITION 202401")
    assert mutation_kinds("ALTER TABLE t APPLY DELETED MASK")
    assert mutation_kinds("ALTER TABLE t UPDATE deleted = 1 WHERE x = 1") == []
    assert mutation_kinds("rows are delete from the cache") == []
    assert mutation_kinds("table_name (str): the table to delete from") == []


def test_scanner_flags_lightweight_delete_forms():
    forms = [
        "DELETE FROM db.t WHERE x = 1",
        "DELETE FROM t ON CLUSTER c WHERE x = 1",
        "DELETE FROM db.t ON CLUSTER c WHERE x = 1",
        "DELETE FROM t IN PARTITION p WHERE x = 1",
        "DELETE FROM db.t ON CLUSTER c IN PARTITION p WHERE x = 1",
        "delete from t on cluster c in partition p where x = 1",
        "DELETE FROM {table} {where_clause}",
        'f"DELETE FROM {self.db}.{self.table} {where}"',
        "f\"DELETE FROM {tables['spans']} WHERE id = 1\"",
        'client.command(f"DELETE FROM {table}")',
        'client.execute("DELETE FROM spans")',
        "execute(DELETE FROM spans)",
        "DELETE FROM `db`.`t` WHERE 1",
        'DELETE FROM "t" WHERE 1',
        "DELETE FROM\n    t\nWHERE x = 1",
        'sql = "DELETE FROM " + table',
        # Schema-qualified or templated tables that start with a prose word.
        "DELETE FROM the.t WHERE x = 1",
        "DELETE FROM its.events WHERE x = 1",
        "DELETE FROM this.table ON CLUSTER c WHERE x = 1",
        "DELETE FROM the{suffix} WHERE x = 1",
        "DELETE FROM it`x` WHERE x = 1",
        "DELETE FROM an'x' WHERE x = 1",
    ]
    for form in forms:
        assert mutation_counts(form) == {_DELETE_FROM: 1}, form


def test_scanner_rejects_delete_from_prose():
    prose = [
        "rows are delete from the cache",
        "we delete from the table when done",
        "Never delete from it twice",
        "delete from each partition in turn",
        "delete from cache on startup",
        "delete from cache in the morning",
        "delete from t and rebuild",
        "table_name (str): the table to delete from",
        "from x import pre_delete\nfrom y import z",
        "from m import bulk_soft_delete\nfrom n import q",
        "DELETE\\s+FROM\\s+",
        "delete from the cache",
        "delete from the cache. Then stop",
        "Never delete from it.",
    ]
    for text in prose:
        assert mutation_counts(text) == {}, text


def test_scanner_flags_alter_delete_forms():
    forms = [
        "ALTER TABLE t DELETE WHERE x = 1",
        "ALTER TABLE db.t DELETE WHERE x = 1",
        "ALTER TABLE t ON CLUSTER c DELETE WHERE x = 1",
        "alter table db.t on cluster c delete where x = 1",
        "ALTER TABLE {db}.{t} DELETE WHERE x = 1",
        "ALTER TABLE {db}.{t} ON CLUSTER {cluster} DELETE WHERE x = 1",
        "ALTER TABLE {x['t']} DELETE WHERE x = 1",
        "ALTER TABLE {x['t']} ON CLUSTER '{c}' DELETE WHERE x = 1",
        'f"ALTER TABLE {name}\n            DELETE WHERE x = 1"',
        'f"ALTER TABLE {db}.{t} " f"DELETE WHERE x = 1"',
        "ALTER TABLE IF EXISTS t DELETE WHERE x = 1",
    ]
    for form in forms:
        assert mutation_counts(form) == {_ALTER_DELETE: 1}, form
    for text in (
        "ALTER TABLE t ON CLUSTER c UPDATE deleted = 1 WHERE x = 1",
        "ALTER TABLE t DROP COLUMN deleted_flag",
        "ALTER TABLE t ADD COLUMN is_deleted UInt8",
        "ALTER TABLE t REMOVE TTL",
    ):
        assert mutation_counts(text) == {}, text


def test_scanner_strips_python_docstrings_only():
    doc = (
        '"""Module doc: delete from\n    organization_id rows."""\n'
        "import os\n\n\n"
        "def f(\n    a,\n) -> None:\n"
        '    """\n    table_name (str): The name of the table to delete from\n'
        '    organization_id (str): the owner\n    """\n'
        '    q = f"""\n    ALTER TABLE {a}\n    DELETE WHERE 1\n    """\n'
        "    return q\n"
    )
    assert mutation_counts(doc)  # the prose alone would be flagged
    assert mutation_counts(_strip_py_docstrings(doc)) == {_ALTER_DELETE: 1}
    ddl_dict = 'ddl = {\n    "k":\n        """DELETE FROM t WHERE 1""",\n}\n'
    assert mutation_counts(_strip_py(ddl_dict)) == {_DELETE_FROM: 1}
    kept = 'x = (\n    """DELETE FROM t WHERE 1"""\n)\n'
    assert mutation_counts(_strip_py(kept)) == {_DELETE_FROM: 1}
    class_doc = 'class A:\n    """delete from t where 1"""\n    x = 1\n'
    assert mutation_counts(_strip_py(class_doc)) == {}
    commented = "# DELETE FROM t WHERE 1\nx = 1\n"
    assert mutation_counts(_strip_py(commented)) == {}


def test_docstring_strip_closing_paren_needs_an_open_signature():
    # ``):`` closing an ``if`` header is not a def signature: the string after it
    # is an ordinary expression and stays scanned.
    if_header = 'if call(\n    a\n):\n    """DELETE FROM t WHERE 1"""\n'
    assert mutation_counts(_strip_py(if_header)) == {_DELETE_FROM: 1}
    # A closed one-line def earlier must not make a later ``):`` look like a
    # signature end.
    closed_def = (
        'def f(a): return 1\nif call(\n    a\n):\n    """DELETE FROM t WHERE 1"""\n'
    )
    assert mutation_counts(_strip_py(closed_def)) == {_DELETE_FROM: 1}
    # A multi-line signature still counts and its docstring is removed.
    signature = (
        "def g(\n    a,\n    b,\n) -> None:\n"
        '    """delete from t where 1"""\n    return a\n'
    )
    assert mutation_counts(_strip_py(signature)) == {}
    async_signature = (
        "async def h(\n    a,\n) -> None:\n"
        '    """delete from t where 1"""\n    return a\n'
    )
    assert mutation_counts(_strip_py(async_signature)) == {}
    one_line = 'def k(a):\n    """delete from t where 1"""\n    return a\n'
    assert mutation_counts(_strip_py(one_line)) == {}


def test_shell_walk_skips_vendored_and_build_dirs(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "REPO_ROOT", tmp_path)
    body = 'clickhouse-client -q "DELETE FROM db.t WHERE 1"\n'
    for name in (
        "venv",
        "env",
        "site-packages",
        "dist",
        "build",
        "vendor",
        "third_party",
    ):
        skipped = tmp_path / "pkg" / name
        skipped.mkdir(parents=True)
        (skipped / "x.sh").write_text(body, encoding="utf-8")
    kept = tmp_path / "scripts"
    kept.mkdir()
    (kept / "run.sh").write_text(body, encoding="utf-8")
    found = _walk_sources(tmp_path, ".sh", _strip_py_comment_lines, _SH_SKIP_DIRS)
    assert sorted(found) == ["scripts/run.sh"]
    # The default skip set (Python / SQL / Go walks) does not hide those dirs.
    assert len(_walk_sources(tmp_path, ".sh", _strip_py_comment_lines)) == 8


def test_scanner_reads_shell_and_yaml_text():
    script = 'clickhouse-client --query "ALTER TABLE t ON CLUSTER c DELETE WHERE 1"\n'
    assert mutation_counts(_strip_py_comment_lines(script)) == {_ALTER_DELETE: 1}
    script = 'clickhouse-client -q "DELETE FROM db.t WHERE 1"\n'
    assert mutation_counts(_strip_py_comment_lines(script)) == {_DELETE_FROM: 1}
    yaml_ttl = "query: |\n  CREATE TABLE t (a Int8) TTL a + INTERVAL 1 DAY\n"
    assert ttl_delete_rules(yaml_ttl, python=True)
    commented = _strip_py_comment_lines("# ALTER TABLE t DELETE WHERE 1\nrun: 1\n")
    assert mutation_counts(commented) == {}
    assert ttl_delete_rules("ttlSecondsAfterFinished: 300", python=True) == []


def test_scanner_counts_each_occurrence():
    text = "DELETE FROM a WHERE 1; delete from b WHERE 2; ALTER TABLE c DELETE WHERE 3"
    assert mutation_counts(text) == {_DELETE_FROM: 2, _ALTER_DELETE: 1}


def test_scanner_reads_go_and_sql_ddl():
    go_ddl = "const ddl = `CREATE TABLE t (a Int8) TTL a + INTERVAL 1 DAY`"
    assert ttl_delete_rules(go_ddl, go=True)
    go_move = "const ddl = \"TTL a + INTERVAL 1 DAY TO VOLUME 'cold'\""
    assert ttl_delete_rules(go_move, go=True) == []
    assert ttl_delete_rules("ttl := time.Hour // cache TTL", go=True) == []
    assert _strip_go_comment_lines("  // DELETE FROM t WHERE 1\nx := 1").strip() == (
        "x := 1"
    )


def test_test_file_exclusion_is_narrow():
    assert _is_test_file(Path("futureagi/tracer/tests/test_x.py"))
    assert _is_test_file(Path("fi-collector/pkg/a/b_test.go"))
    assert _is_test_file(Path("fi-collector/pkg/a/testdata/x.go"))
    assert not _is_test_file(Path("futureagi/tracer/services/tests_helper.py"))
    assert not _is_test_file(Path("futureagi/bin/test-db-init.sql"))
    assert not _is_test_file(Path("fi-collector/pkg/a/b.go"))


# --------------------------------------------------------------------------
# The repository
# --------------------------------------------------------------------------


def test_v2_schema_files_declare_no_new_ttl_delete():
    sources = _schema_sources()
    assert sources, "no v2 schema files found"
    for name, text in sources.items():
        found = ttl_delete_rules(text)
        if name in FROZEN_TTL_FILES:
            assert found, f"{name} is allowlisted but has no TTL DELETE; drop it"
        else:
            assert not found, (
                f"{name}: TTL DELETE or an actionless TTL (DELETE is the default) "
                f"is not allowed under the soft-delete-only ruling: {found}"
            )
    for name in FROZEN_TTL_FILES:
        assert name in sources, f"allowlisted schema file {name} no longer exists"


def test_v2_schema_files_set_no_new_ttl_only_drop_parts():
    sources = _schema_sources()
    for name, text in sources.items():
        found = bool(_TTL_ONLY_DROP_PARTS.search(text))
        if name in FROZEN_TTL_ONLY_DROP_PARTS_FILES:
            assert found, f"{name} is allowlisted but does not set it; drop it"
        else:
            assert not found, f"{name}: ttl_only_drop_parts = 1 is not allowed"


def test_python_ddl_declares_no_ttl_delete_or_ttl_only_drop_parts():
    sources = _python_sources()
    assert sources, "no Python sources found"
    for rel, text in sources.items():
        found = ttl_delete_rules(text, python=True)
        assert not found, f"{rel}: TTL DELETE or actionless TTL in DDL: {found}"
        if _TTL_ONLY_DROP_PARTS.search(text):
            assert rel in PY_TTL_ONLY_DROP_PARTS_ALLOWLIST, (
                f"{rel}: ttl_only_drop_parts = 1 is not allowed"
            )
    for rel in PY_TTL_ONLY_DROP_PARTS_ALLOWLIST:
        assert rel in sources, f"allowlisted file {rel} no longer exists"


def test_sql_outside_v2_schema_declares_no_ttl_delete_or_ttl_only_drop_parts():
    sources = {
        rel: text
        for rel, text in _sql_sources().items()
        if not rel.startswith(SCHEMA_REL_PREFIX)
    }
    assert sources, "no SQL files found outside the v2 schema"
    for rel, text in sources.items():
        found = ttl_delete_rules(text)
        assert not found, f"{rel}: TTL DELETE or actionless TTL in SQL: {found}"
        assert not _TTL_ONLY_DROP_PARTS.search(text), (
            f"{rel}: ttl_only_drop_parts = 1 is not allowed"
        )


def test_shell_and_deploy_files_declare_no_ttl_delete_or_ttl_only_drop_parts():
    sources = _ops_sources()
    assert sources, "no shell or deploy files found"
    for rel, text in sources.items():
        found = ttl_delete_rules(text, python=True)
        assert not found, f"{rel}: TTL DELETE or actionless TTL: {found}"
        assert not _TTL_ONLY_DROP_PARTS.search(text), (
            f"{rel}: ttl_only_drop_parts = 1 is not allowed"
        )


def _require_collector_sources() -> dict[str, str]:
    sources = _go_sources()
    if not sources:
        # A partial checkout (backend image without fi-collector) cannot scan it;
        # hosted CI always has the full repository and must not skip.
        assert not os.environ.get("GITHUB_ACTIONS"), "fi-collector Go sources missing"
    return sources


def test_collector_go_declares_no_ttl_delete_or_ttl_only_drop_parts():
    for rel, text in _require_collector_sources().items():
        found = ttl_delete_rules(text, go=True)
        assert not found, f"{rel}: TTL DELETE or actionless TTL in DDL: {found}"
        assert not _TTL_ONLY_DROP_PARTS.search(text), (
            f"{rel}: ttl_only_drop_parts = 1 is not allowed"
        )


def test_clickhouse_hard_deletes_stay_inside_the_allowlist():
    sources = {
        **_python_sources(),
        **_sql_sources(),
        **_require_collector_sources(),
        **_ops_sources(),
    }
    assert sources, "no sources found"
    problems: list[str] = []
    for rel, text in sorted(sources.items()):
        if rel in ERASURE_EXEMPT_FILES:
            continue
        found = mutation_counts(text)
        if rel.startswith(EE_CLOUD_PREFIX):
            ceiling = EE_MUTATION_CEILINGS.get(rel, ({}, ""))[0]
            over = {k: n for k, n in found.items() if n > ceiling.get(k, 0)}
            if over:
                problems.append(f"{rel}: found {found}, EE ceiling {ceiling}")
            continue
        allowed = MUTATION_ALLOWLIST.get(rel, ({}, ""))[0]
        if found != allowed:
            problems.append(f"{rel}: found {found}, allowlist permits {allowed}")
    assert not problems, (
        "hard-delete statements differ from the per-occurrence allowlist (soft "
        "delete only; a new delete needs an owner-reviewed entry with a reason, "
        "a removed one must lower its count): " + "; ".join(problems)
    )


def test_allowlists_name_existing_files_and_give_reasons():
    for rel in (*MUTATION_ALLOWLIST, *ERASURE_EXEMPT_FILES):
        assert (REPO_ROOT / rel).is_file(), f"allowlisted file {rel} does not exist"
    if (REPO_ROOT / EE_CLOUD_PREFIX).is_dir():
        for rel in EE_MUTATION_CEILINGS:
            assert (REPO_ROOT / rel).is_file(), f"EE ceiling file {rel} does not exist"
    for _counts, reason in (
        *MUTATION_ALLOWLIST.values(),
        *EE_MUTATION_CEILINGS.values(),
    ):
        assert reason.strip()
    for table in (
        FROZEN_TTL_FILES,
        FROZEN_TTL_ONLY_DROP_PARTS_FILES,
        PY_TTL_ONLY_DROP_PARTS_ALLOWLIST,
        ERASURE_EXEMPT_FILES,
    ):
        assert all(reason.strip() for reason in table.values())
    for counts, _reason in MUTATION_ALLOWLIST.values():
        assert counts and all(n > 0 for n in counts.values())
