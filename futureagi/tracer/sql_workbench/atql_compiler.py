"""Fail-closed compiler for the two SQL Workbench ATQL tiers.

TrajectDB accepts ATQL on the query endpoint, but the endpoint is intentionally
generic.  This module gives SQL Workbench a smaller contract.  Tier 1 keeps a
normal SELECT and allows only the three ATQL predicates in a WHERE expression.
Tier 2 is an anchored grammar for the diagnostic statements that need an
ownership lookup before they are sent to TrajectDB.

The tiers go to different routes, which read a backslash in a literal
differently (1.14.2). Tier 1 is sent to ``POST /``, where ``\\'`` is a quote like
``''``: every scan and every literal here follows that. Tier 2 is sent to
``/api/v1/query`` under the standard dialect, where a backslash is itself, so a
statement with one is refused rather than read in two ways.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Literal

from tracer.services.trajectdb.apply_schema import sql_literal

from .catalog import Scope, ownership_predicates
from .compiler import (
    SQLGLOT_DIALECT,
    CompiledSQL,
    UnsafeQuery,
    compile_query,
    compile_span_predicate,
)

MAX_ATQL_TEXT = 1024
MAX_CLUSTER_K = 20
TRACE_ID = re.compile(r"[0-9a-fA-F-]{16,64}\Z")
SESSION_ID = re.compile(r"[0-9A-Za-z_-]{1,128}\Z")

DENIED_PREFIXES = (
    "REPLAY", "PROMOTE", "HYBRID SEARCH", "RECALL MEMORY", "ANALYZE CACHE",
    "MINE DPO", "MINE GRPO", "ROLLOUT_FOREST", "SHOW LINEAGE", "ARCHIVE",
    "PURGE", "DELETE", "UPDATE", "INSERT", "CREATE", "DROP", "ALTER",
    "VACUUM", "OPTIMIZE", "FLUSH", "COMPACT", "BACKUP", "RESTORE",
    "SET ROLE", "GRANT", "REVOKE", "SYSTEM",
)


@dataclass(frozen=True)
class CompiledATQL:
    statement: str
    tier: Literal[1, 2]
    tabular: bool
    command: str | None = None
    identifiers: tuple[str, ...] = ()

    @property
    def pinnable(self) -> bool:
        """Whether a dashboard widget can show it: the rows of a SELECT. CLUSTER
        gives rows too, but new clusters under new names with every refresh."""
        return self.tier == 1


NOT_PINNABLE = (
    "Diagnostic ATQL commands (SHOW TREE, DIFF TRAJECTORIES, CLUSTER) cannot be on a "
    "dashboard. Use a SELECT ... WHERE TRAJECTORY/MATCHES/SIMILAR_TO query instead."
)


def _clean(statement: str) -> str:
    if not isinstance(statement, str) or not statement.strip():
        raise UnsafeQuery("ATQL query is required.")
    if len(statement.encode("utf-8")) > 32_768:
        raise UnsafeQuery("ATQL query is too large.")
    # Reject statement separators and comments only when they are SQL syntax.
    # A quoted ATQL search/pattern is data, so values such as ``a--b`` remain
    # valid while ``'x' -- leak`` and ``'x'; SELECT ...`` fail closed.
    quote = False
    i = 0
    while i < len(statement):
        ch = statement[i]
        nxt = statement[i + 1] if i + 1 < len(statement) else ""
        if quote:
            if ch == "\\" or (ch == "'" and nxt == "'"):
                i += 2
                continue
            if ch == "'":
                quote = False
            i += 1
            continue
        if ch == "'":
            quote = True
            i += 1
            continue
        if ch == ";" or (ch == "-" and nxt == "-") or (ch == "/" and nxt == "*"):
            raise UnsafeQuery("Multiple statements and comments are not allowed.")
        i += 1
    if quote:
        raise UnsafeQuery("Unterminated ATQL string.")
    return statement.strip()


def _deny(statement: str) -> None:
    upper = statement.lstrip().upper()
    if any(upper == prefix or upper.startswith(prefix + " ") for prefix in DENIED_PREFIXES):
        raise UnsafeQuery("This ATQL command is not available in SQL Workbench.")


def _quoted(value: str, label: str) -> str:
    if len(value) > MAX_ATQL_TEXT or any(ord(ch) < 0x20 for ch in value):
        raise UnsafeQuery(f"{label} is too long or contains control characters.")
    # The text between the quotes of a literal for ``POST /``. Doubling the
    # quotes alone would let a backslash before one end the literal.
    return sql_literal(value)[1:-1]


def _check_pattern(pattern: str) -> None:
    """What TrajectDB would answer only with "parse error" after the run began."""
    example = "Example: TRAJECTORY 'LLM -> TOOL(ERROR)'."
    depth = 0
    steps = [""]
    i = 0
    while i < len(pattern):
        if depth == 0 and pattern[i : i + 2] in {"->", ">>"}:
            steps.append("")
            i += 2
            continue
        depth += {"(": 1, ")": -1}.get(pattern[i], 0)
        if depth < 0:
            break
        steps[-1] += pattern[i]
        i += 1
    if depth:
        raise UnsafeQuery(f"The TRAJECTORY pattern has an unmatched parenthesis. {example}")
    if not all(step.strip() for step in steps):
        raise UnsafeQuery(
            f"The TRAJECTORY pattern needs a step on both sides of -> and >>. {example}"
        )


def _extract_predicates(sql: str) -> tuple[str, list[str]]:
    """Replace prefix ATQL predicates with SQLGlot-safe function placeholders."""
    out: list[str] = []
    values: list[str] = []
    i = 0
    pattern = re.compile(r"\b(TRAJECTORY|MATCHES|SIMILAR_TO)\b", re.I)
    while i < len(sql):
        match = pattern.search(sql, i)
        if not match:
            out.append(sql[i:])
            break
        # Ignore occurrences inside a string literal.  This small scanner also
        # detects an unterminated literal before SQLGlot sees it.
        quote = False
        j = i
        while j < match.start() or quote:
            if j >= len(sql):
                raise UnsafeQuery("Unterminated ATQL string.")
            if quote and (sql[j] == "\\" or sql[j : j + 2] == "''"):
                j += 2
                continue
            if sql[j] == "'":
                quote = not quote
            j += 1
        if j > match.start():
            # The word is part of a literal: go on behind it.
            out.append(sql[i:j])
            i = j
            continue
        out.append(sql[i:match.start()])
        j = match.end()
        while j < len(sql) and sql[j].isspace():
            j += 1
        if j >= len(sql) or sql[j] != "'":
            raise UnsafeQuery(f"{match.group(1).upper()} must be followed by a quoted value.")
        j += 1
        chars: list[str] = []
        while j < len(sql):
            ch = sql[j]
            if ch == "\\" and sql[j + 1 : j + 2] in {"\\", "'"}:
                chars.append(sql[j + 1])
                j += 2
                continue
            if ch == "'":
                if j + 1 < len(sql) and sql[j + 1] == "'":
                    chars.append("'")
                    j += 2
                    continue
                break
            chars.append(ch)
            j += 1
        if j >= len(sql):
            raise UnsafeQuery("Unterminated ATQL string.")
        value = "".join(chars)
        if match.group(1).upper() == "TRAJECTORY":
            _check_pattern(value)
        escaped = _quoted(value, match.group(1).upper())
        slot = len(values)
        values.append(escaped)
        name = match.group(1).lower()
        k = None
        j += 1
        if name == "similar_to":
            top = re.match(r"\s+TOP\s+([0-9]+)", sql[j:], re.I)
            if top:
                k = int(top.group(1))
                if not 1 <= k <= 500:
                    raise UnsafeQuery("SIMILAR_TO TOP must be between 1 and 500.")
                j += top.end()
            values[slot] = f"{escaped}\x00{k or 500}"
        out.append(f"__tdb_atql_{name}({slot})")
        i = j
    return "".join(out), values


def compile_tier1(sql: str, scope: Scope) -> CompiledATQL:
    statement = _clean(sql)
    _deny(statement)
    # These names are private compiler markers. Reject them before extraction
    # so a caller cannot submit a marker directly and bypass restoration into
    # a raw TrajectDB function call.
    if "__tdb_atql_" in statement.lower():
        raise UnsafeQuery("ATQL placeholder functions are reserved.")
    if not re.match(r"(?is)^(?:WITH\b|SELECT\b)", statement):
        raise UnsafeQuery("ATQL Tier 1 must be a SELECT query.")
    rewritten, values = _extract_predicates(statement)
    if values:
        # The markers are deliberately ordinary scalar functions while the
        # SQLGlot compiler runs.  They are valid only as predicates in WHERE,
        # never as selected expressions, JOIN keys, or arbitrary function
        # calls that could make a raw ATQL fragment reach TrajectDB.
        from sqlglot import exp, parse_one

        try:
            marker_tree = parse_one(rewritten, read=SQLGLOT_DIALECT)
        except Exception as exc:
            raise UnsafeQuery("Invalid ATQL predicate syntax.") from exc
        for marker in marker_tree.find_all(exp.Anonymous):
            if not marker.name.lower().startswith("__tdb_atql_"):
                continue
            where = marker.parent
            while where is not None and not isinstance(where, exp.Where):
                where = where.parent
            if where is None:
                raise UnsafeQuery("ATQL predicates are allowed only in WHERE.")
            select = marker.parent
            while select is not None and not isinstance(select, exp.Select):
                select = select.parent
            if select is None or select.args.get("joins"):
                raise UnsafeQuery("ATQL predicates require a SELECT without JOINs.")
            relations = {
                source.name.lower()
                for source in select.find_all(exp.Table)
                if source.parent is not None
            }
            if not relations.intersection({"spans", "traces"}):
                raise UnsafeQuery("ATQL predicates are supported only on spans or traces.")
    # Plain SQL remains protected by the existing dual-pass compiler.  The
    # placeholders are restored only after the physical sources are scoped.
    query = compile_query(rewritten, replace(scope, span_predicates=bool(values)))
    compiled = str(query)
    restored = 0
    for name in ("trajectory", "matches", "similar_to"):
        token = re.compile(rf"__tdb_atql_{name}\(([0-9]+)\)")
        def restore(match: re.Match[str], name: str = name) -> str:
            nonlocal restored
            restored += 1
            slot = int(match.group(1))
            if slot >= len(values):
                raise UnsafeQuery("ATQL placeholder validation failed.")
            value = values[slot]
            if name == "similar_to":
                text, k = value.split("\x00", 1)
                return f"SIMILAR_TO '{text}' TOP {k}"
            return f"{name.upper()} '{value}'"
        compiled = token.sub(restore, compiled)
    if restored != len(values) or "__tdb_atql_" in compiled:
        raise UnsafeQuery("ATQL placeholder validation failed.")
    if "__tdb_atql_" in rewritten and "JOIN" in statement.upper():
        raise UnsafeQuery("ATQL predicates cannot be used with JOIN queries.")
    return CompiledATQL(CompiledSQL.of(compiled, query.outputs, query.labels), 1, True)


_PLACEHOLDER = re.compile(r"'(<[^'>]*>)'")

_SHOW_TREE = re.compile(r"^SHOW\s+TREE\s+'([0-9a-fA-F-]{16,64})'$", re.I)
_DIFF = re.compile(r"^DIFF\s+TRAJECTORIES\s+'([0-9a-fA-F-]{16,64})'\s+VS\s+'([0-9a-fA-F-]{16,64})'$", re.I)
_VOICE = re.compile(r"^ANALYZE\s+VOICE\s+'([0-9A-Za-z_-]{1,128})'$", re.I)
_CLUSTER = re.compile(r"^CLUSTER\s+(FAILURES|SPANS|TRACES|USERS|SESSIONS)\s+K\s*=\s*([0-9]+)(?:\s+WHERE\s+(.+))?$", re.I)


def compile_tier2(statement: str, scope: Scope, *, single_node: bool = False) -> CompiledATQL:
    statement = _clean(statement)
    _deny(statement)
    if "\\" in statement:
        raise UnsafeQuery("This ATQL command cannot contain a backslash.")
    if match := _PLACEHOLDER.search(statement):
        raise UnsafeQuery(f"Replace {match.group(1)} with an id from your project.")
    match = _SHOW_TREE.fullmatch(statement)
    if match:
        return CompiledATQL(statement, 2, False, "SHOW TREE", (match.group(1),))
    match = _DIFF.fullmatch(statement)
    if match:
        if match.group(1).lower() == match.group(2).lower():
            raise UnsafeQuery("DIFF TRAJECTORIES needs two different trace ids.")
        return CompiledATQL(statement, 2, False, "DIFF TRAJECTORIES", (match.group(1), match.group(2)))
    match = _VOICE.fullmatch(statement)
    if match:
        return CompiledATQL(statement, 2, False, "ANALYZE VOICE", (match.group(1),))
    match = _CLUSTER.fullmatch(statement)
    if match:
        k = int(match.group(2))
        if not 2 <= k <= MAX_CLUSTER_K:
            raise UnsafeQuery("CLUSTER K must be between 2 and 20.")
        predicate = match.group(3)
        if predicate:
            # Validate the optional predicate using the same AST compiler. A
            # scalar expression cannot introduce a relation or a subquery.
            from sqlglot import exp, parse_one
            try:
                tree = parse_one(f"SELECT 1 WHERE {predicate}", read=SQLGLOT_DIALECT)
            except Exception as exc:
                raise UnsafeQuery("CLUSTER WHERE is not a valid predicate.") from exc
            if not isinstance(tree, exp.Select) or tree.args.get("from_") is not None:
                raise UnsafeQuery("CLUSTER WHERE may contain only scalar predicates.")
            if any(isinstance(node, exp.Subquery | exp.Table) for node in tree.walk()):
                raise UnsafeQuery("CLUSTER WHERE may contain only scalar predicates.")
            # Sent as it was parsed, not as it was typed, and with the catalog's
            # columns: the statement reads the stored spans, provider call logs
            # included, and answers NULL for a column that they do not have.
            predicate = compile_span_predicate(predicate)
            if "\\" in predicate:
                raise UnsafeQuery("This ATQL command cannot contain a backslash.")
        start_ns = int(scope.start.timestamp() * 1_000_000_000)
        end_ns = int(scope.end.timestamp() * 1_000_000_000)
        injected = (
            f"{ownership_predicates(scope)['spans']} "
            f"AND start_ns >= {start_ns} AND start_ns <= {end_ns}"
        )
        statement = f"CLUSTER {match.group(1).upper()} K = {k} WHERE {injected}"
        if predicate:
            statement += f" AND ({predicate})"
        return CompiledATQL(statement, 2, True, "CLUSTER", (match.group(1).upper(), str(k), predicate or ""))
    raise UnsafeQuery("Unsupported ATQL command.")


def compile_atql(statement: str, scope: Scope, *, single_node: bool = False) -> CompiledATQL:
    """Compile either tier, selecting Tier 2 only for its closed commands."""
    cleaned = _clean(statement)
    if re.match(r"(?i)^(SHOW|DIFF|ANALYZE|CLUSTER)\b", cleaned):
        return compile_tier2(cleaned, scope, single_node=single_node)
    return compile_tier1(cleaned, scope)


def ownership_sql(scope: Scope, identifiers: tuple[str, ...], *, session: bool = False) -> tuple[str, dict[str, str]]:
    """Return the bounded preflight query for a diagnostic command.

    By project alone: no writer fills in a session's ``org_id``, and for spans
    see ``ownership_predicates``.
    """
    column = "trace_session_id" if session else "trace_id"
    placeholders = ", ".join(f"{{id{i}:String}}" for i in range(len(identifiers)))
    sql = (
        f"SELECT DISTINCT {column} FROM {('curated_trace_sessions' if session else 'spans')} "
        "WHERE project_id = {project:String} "
        f"AND {column} IN ({placeholders}) LIMIT {len(identifiers)}"
    )
    params = {"project": str(scope.project_id)}
    params.update({f"id{i}": value for i, value in enumerate(identifiers)})
    return sql, params


def preflight_ownership(client: Any, compiled: CompiledATQL, scope: Scope, token: str) -> None:
    """Verify every diagnostic identifier under the project-scoped token.

    The same generic message is used for a missing id and an id owned by a
    different project.  No diagnostic statement is dispatched before this
    check succeeds.
    """
    if compiled.command not in {"SHOW TREE", "DIFF TRAJECTORIES", "ANALYZE VOICE"}:
        return
    session = compiled.command == "ANALYZE VOICE"
    query, params = ownership_sql(scope, compiled.identifiers, session=session)
    try:
        result = client.query(
            query,
            params,
            auth_token=token,
            timeout_seconds=3,
            dialect="standard",
        )
    except Exception as exc:
        # A missing optional schema, a transient lookup failure and an empty
        # ownership result are intentionally indistinguishable to callers.
        raise UnsafeQuery("Trace not found") from exc
    found = {str(row[0]) for row in result.rows if row}
    if not set(compiled.identifiers) <= found:
        # A session id is as sensitive as a trace id.  Keep one externally
        # visible response so callers cannot distinguish a foreign identifier
        # from an identifier that does not exist.
        raise UnsafeQuery("Trace not found")


# What a tenant token may not run even for the tenant's own data. TrajectDB asks
# for an admin role here, and then filters nothing: the statement shows every
# span under the id, whoever stored it, and the sender chooses the id.
PRIVILEGED_COMMANDS = frozenset({"SHOW TREE", "ANALYZE VOICE"})


def privileged_command(statement: str) -> CompiledATQL | None:
    """The diagnostic a compiled statement is, if it needs the service key. Only
    the whole anchored form counts, so no other text runs under that key."""
    for command, grammar in (("SHOW TREE", _SHOW_TREE), ("ANALYZE VOICE", _VOICE)):
        if match := grammar.fullmatch(statement):
            return CompiledATQL(statement, 2, False, command, (match.group(1),))
    return None


def verify_sole_owner(client: Any, compiled: CompiledATQL, project_id: Any, *, timeout_seconds: float = 3) -> int:
    """How many spans the statement may show, once every one of them is proven
    to be the project's. ``client`` must see all projects.

    ``preflight_ownership`` proves that the project has a span under the id.
    That is not enough for a privileged command: another project may have
    stored spans under the same id. A shared, a foreign and an unknown id get
    one answer.
    """
    project = str(project_id)
    target = compiled.identifiers[0]

    def rows(sql: str, params: dict[str, Any]) -> list[tuple]:
        return client.query(sql, params, timeout_seconds=timeout_seconds).rows

    try:
        if not project or compiled.command not in PRIVILEGED_COMMANDS:
            raise UnsafeQuery("Trace not found")
        traces = {target}
        if compiled.command == "ANALYZE VOICE":
            # A voice session has no project, only a trace. The report joins all
            # sessions and turns that share a session id or a trace id with the
            # target, so each trace among those must be the project's.
            traces, names = set(), {target}
            for _ in range(2):
                found = [
                    row
                    for table in ("voice_sessions", "voice_turns")
                    for row in rows(
                        f"SELECT DISTINCT session_id, trace_id FROM {table} "
                        "WHERE session_id IN {names:Array(String)} OR trace_id IN {names:Array(String)}",
                        {"names": sorted(names)},
                    )
                ]
                traces = {str(trace or "") for _, trace in found}
                names |= {str(value) for row in found for value in row if value}
        spans = 0
        for trace in traces:
            [(own, total)] = rows(
                "SELECT countIf(project_id = {project:String}), count() "
                "FROM spans WHERE trace_id = {trace:String}",
                {"project": project, "trace": trace},
            )
            if not own or own != total:
                raise UnsafeQuery("Trace not found")
            spans += int(own)
        if not traces:
            raise UnsafeQuery("Trace not found")
        return spans
    except UnsafeQuery:
        raise
    except Exception as exc:
        raise UnsafeQuery("Trace not found") from exc


__all__ = ["PRIVILEGED_COMMANDS", "CompiledATQL", "compile_atql", "compile_tier1", "compile_tier2", "ownership_sql", "preflight_ownership", "privileged_command", "verify_sole_owner"]
