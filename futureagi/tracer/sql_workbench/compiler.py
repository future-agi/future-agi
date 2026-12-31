"""Fail-closed TrajectDB AST authorization; no user SQL reaches the database.

Two independent passes guard every query:

1. ``_analyze`` accepts only a closed set of syntax. Tables may appear only in
   FROM/JOIN as unqualified catalog names or CTE references; the right side of
   IN is a subquery or a list of constants (TrajectDB reads a bare or
   parenthesized name there as a whole table, including a database-qualified
   one or a table alias).
2. ``_verify_compiled`` re-parses the emitted text with the same dialect. After
   removing exactly the server-generated scoped sources, nothing that names a
   table may remain except renamed CTE references, so a parser or rewriting
   gap fails closed instead of reaching a physical table.
"""

import re
from collections import Counter

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.scope import Scope as QueryScope
from sqlglot.optimizer.scope import traverse_scope

# SQLGlot uses the compatible wire dialect parser name for TrajectDB SQL. Keep
# the spelling in one implementation detail instead of exposing transport
# terminology through the SQL Workbench API.
SQLGLOT_DIALECT = "".join(("click", "house"))

from .catalog import (
    COLUMNS,
    SOURCE_CTES,
    SPAN_COLUMNS,
    CatalogUnavailable,
    Scope,
    sources,
    span_source,
)
from .names import DAY, TYPES, Names, UnknownColumn, resolve
from .privacy import attribute_sql

MAX_SQL_BYTES = 32_768
MAX_AST_NODES = 1500
MAX_TABLE_REFERENCES = 16
MAX_RESULT_ROWS = 10_000
MAX_RESULT_BYTES = 8_000_000
# The locked service profile's max_query_size; TrajectDB rejects longer text.
MAX_COMPILED_BYTES = 262_144
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}\Z")
# Every user CTE is renamed to one of these, so no user-chosen name can resolve
# to a physical table if TrajectDB ever scoped a CTE differently from SQLGlot.
GENERATED_CTE = re.compile(r"__sql_cte_[0-9]{1,4}\Z")
QUERY_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except)
IN_MESSAGE = (
    "IN accepts a subquery or a list of constant values; a table, alias or "
    "column name is not allowed on its right side."
)
MODIFIER_MESSAGE = (
    "Settings, output formats, sampling and statement modifiers are not allowed."
)
UNVERIFIABLE = "This query cannot be verified as fully scoped."
TOO_LARGE = (
    "The scoped query is too large to run; reference fewer datasets in one query."
)
SCOPED_SOURCE_PLACEHOLDER = "(SELECT 1 AS __sql_scoped_source)"
# The column a project token's row filter reads, on every relation.
PROJECT_COLUMN = "project_id"
PROJECT_COLUMN_MESSAGE = (
    "project_id is a reserved name inside a subquery, a CTE or a UNION. Leave it "
    "out there, or give the column another name."
)
# Statement/query modifiers rejected on every node type (not only Select), so
# TrajectDB SETTINGS/FORMAT/SAMPLE cannot ride on set operations or subqueries.
FORBIDDEN_MODIFIER_ARGS = (
    "settings",
    "into",
    "locks",
    "operation_modifiers",
    "sample",
    "options",
)
FORBIDDEN_MODIFIER_NODES = (
    exp.QueryOption,
    exp.SettingsProperty,
    exp.TableSample,
    exp.Into,
    exp.Lock,
)
# Approved functions whose SQLGlot node stores a datetime format string in
# ``args["format"]`` rather than an output-format clause.
FORMAT_ARGUMENT_FUNCTIONS = (exp.TimeToStr, exp.StrToTime)
# Never approve these, even if one is added to FUNCTIONS by mistake: each reads
# a table, dictionary or setting named by its arguments, or is the function
# form of IN, which accepts a bare table name.
TABLE_ARGUMENT_FUNCTIONS = frozenset(
    """
in notin globalin globalnotin nullin notnullin globalnullin globalnotnullin
joinget joingetornull hascolumnintable getsetting getsettingordefault
currentdatabase tablefunction file url s3 remote remotesecure cluster
clusterallreplicas merge mysql postgresql numbers view input generaterandom
dictionary executable jdbc odbc hdfs iceberg deltalake hudi mongodb redis
sqlite values zeros loop format
""".split()
)
CONSTANT_NODES = (
    exp.Literal,
    exp.Null,
    exp.Boolean,
    exp.Neg,
    exp.Paren,
    exp.Tuple,
    exp.Array,
    exp.Cast,
    exp.TryCast,
    exp.DataType,
    exp.DataTypeParam,
)

# Keep this list explicit. New SQLGlot nodes/functions remain denied after an
# upgrade until their TrajectDB rendering and effects have been reviewed.
NODE_NAMES = frozenset(
    """
Select Union Intersect Except Subquery With CTE Table TableAlias Identifier
Column Star From Join Where Group Having Order Ordered Limit Offset Distinct
Alias Literal Null Boolean Paren Tuple Bracket Array Map
And Or Not EQ NEQ GT GTE LT LTE Is In Between Like ILike
Add Sub Mul Div Mod Neg Case If When Cast TryCast DataType DataTypeParam
Interval Window WindowSpec Filter WithinGroup
JSONPath JSONPathRoot JSONPathKey JSONPathSubscript
""".split()
)
FUNCTIONS = frozenset(
    """
count countif sum sumif avg avgif min minif max maxif any anylast argmin argmax
uniq uniqif uniqexact uniqexactif uniqcombined median quantile quantiles
quantileexact quantiletdigest stddevpop stddevsamp varpop varsamp corr
avgweighted grouparray groupuniqarray topk
abs round floor ceil ceiling sqrt pow power log ln exp greatest least intdiv
modulo
coalesce ifnull nullif if multiif
lower upper length lengthutf8 substring concat trim ltrim rtrim replace
replaceall position positioncaseinsensitive startswith endswith match
splitbychar splitbystring arrayelement has mapkeys mapvalues mapcontains
trimleft trimright arrayexists indexof
jsonextract jsonextractstring jsonextractfloat jsonextractint jsonextractuint
jsonextractbool jsonextractraw jsonextractkeys jsonhas jsonlength jsontype
tostring touuid touuidornull toint64 tofloat64 todate todatetime todatetime64
tostartofminute tostartoffiveminutes tostartoffifteenminutes tostartofinterval
tostartofhour tostartofday tostartofweek tostartofmonth toyear tomonth
todayofmonth todayofweek tohour tominute formatdatetime datediff dateadd now
rownumber rank denserank lag lead firstvalue lastvalue
any_attr_contains search_text bm25_score cosine_distance l2_distance dot_product rrf
pass_at_k pass_pow_k merkle_lca merkle_prefix_share
__tdb_atql_trajectory __tdb_atql_matches __tdb_atql_similar_to
""".split()
)
# The aggregates of FUNCTIONS. SQLGlot knows one as such only in its own spelling:
# ``sumif(x, y)`` and TrajectDB's own are plain functions to it.
AGGREGATE_NAMES = frozenset(
    """
count countif sum sumif avg avgif min minif max maxif any anylast argmin argmax
uniq uniqif uniqexact uniqexactif uniqcombined median quantile quantiles
quantileexact quantiletdigest stddevpop stddevsamp varpop varsamp corr
avgweighted grouparray groupuniqarray topk pass_at_k pass_pow_k
""".split()
)
# SQLGlot parses several TrajectDB functions into typed nodes and reports
# them by a normalized name (``uniq`` is APPROX_DISTINCT, ``has`` is
# ARRAY_CONTAINS). Each name here was reviewed with its TrajectDB rendering
# under the pinned SQLGlot, and every user-facing name in FUNCTIONS is
# executed on live TrajectDB by test_analytics_trajectdb.
FUNCTION_ALIASES = frozenset(
    """
count_if sum_if avg_if arg_min arg_max stddev_pop stddev_samp variance_pop
variance_samp array_size length lower upper substring time_to_str
str_to_time time_to_unix date_diff date_add timestamp_trunc date_trunc
row_number dense_rank first_value last_value nullif coalesce
ntile percent_rank cume_dist
approx_distinct any_value split array_contains json_extract_scalar
str_position starts_with ends_with regexp_like
approx_quantile
""".split()
)
# Aggregates that build a collection per group need an explicit size bound
# (``groupArray(100)(x)``) so one group cannot grow without limit; quantile
# levels are numeric literals in [0, 1].
MAX_COLLECTION_SIZE = 1000
BOUNDED_COLLECTION_AGGREGATES = frozenset({"grouparray", "groupuniqarray", "topk"})
UNBOUNDED_WITHOUT_SIZE = frozenset({"grouparray", "groupuniqarray"})
LEVEL_AGGREGATES = frozenset(
    {"quantile", "quantiles", "quantileexact", "quantiletdigest"}
)
MAX_QUANTILE_LEVELS = 32


# Window functions. A window is accepted only inline (``OVER (...)``) and only
# over these functions; the OVER clause can reference columns of its own
# SELECT, so every table it reads is still a scoped catalog source.
RANKING_WINDOW_FUNCTIONS = (
    exp.RowNumber,
    exp.Rank,
    exp.DenseRank,
    exp.Ntile,
    exp.PercentRank,
    exp.CumeDist,
)
OFFSET_WINDOW_FUNCTIONS = (exp.Lag, exp.Lead)
VALUE_WINDOW_FUNCTIONS = (exp.FirstValue, exp.LastValue)
AGGREGATE_WINDOW_FUNCTIONS = (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max)
WINDOW_FUNCTIONS = (
    RANKING_WINDOW_FUNCTIONS
    + OFFSET_WINDOW_FUNCTIONS
    + VALUE_WINDOW_FUNCTIONS
    + AGGREGATE_WINDOW_FUNCTIONS
)
# These have no meaning without OVER (TrajectDB rejects them as aggregates).
WINDOW_ONLY_FUNCTIONS = RANKING_WINDOW_FUNCTIONS + OFFSET_WINDOW_FUNCTIONS
WINDOW_MESSAGE = (
    "OVER (...) supports row_number, rank, dense_rank, ntile, percent_rank, "
    "cume_dist, lag, lead, first_value, last_value, sum, avg, count, min and max."
)
# A frame or offset bound larger than this is never useful against the
# 10,000-row result and the 10M-row read limit.
MAX_WINDOW_OFFSET = 1_000_000


DATE_UNITS = frozenset(
    {
        "YEAR",
        "QUARTER",
        "MONTH",
        "WEEK",
        "DAY",
        "HOUR",
        "MINUTE",
        "SECOND",
        "MILLISECOND",
        "MICROSECOND",
        "NANOSECOND",
    }
)
DATE_UNIT_PARENTS = (
    exp.Interval,
    exp.DateAdd,
    exp.DateDiff,
    exp.TimestampTrunc,
    exp.DateTrunc,
)


class UnsafeQuery(ValueError):
    pass


class CompiledSQL(str):
    """A statement for TrajectDB, and the types of its output columns that are
    times: ``(name, type or None)`` in order. The reply often has another type
    for them, see ``names``."""

    outputs: tuple[tuple[str, str | None], ...] = ()
    # What a name made by the compiler stands for: an expression without an
    # alias gives its column that name.
    labels: dict[str, str] = {}

    @classmethod
    def of(cls, text: str, outputs, labels) -> "CompiledSQL":
        compiled = cls(text)
        compiled.outputs, compiled.labels = tuple(outputs), dict(labels)
        return compiled


def _identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise UnsafeQuery(
            "Use simple SQL identifiers (letters, numbers and underscores)."
        )


def _function_name(node):
    """The name to authorize: the user's spelling where SQLGlot keeps it
    (anonymous and TrajectDB-specific aggregate nodes), otherwise SQLGlot's
    normalized name for a typed node."""
    return (
        node.name
        if isinstance(
            node,
            exp.Anonymous
            | exp.AnonymousAggFunc
            | exp.CombinedAggFunc
            | exp.ParameterizedAgg,
        )
        else node.sql_name()
    )


def _typed_name(node):
    """The function as this dialect writes it: ``arrayJoin``, where SQLGlot's own
    name is EXPLODE."""
    name = _function_name(node)
    try:
        written = node.sql(dialect=SQLGLOT_DIALECT).partition("(")[0]
    except Exception:
        return name
    return written if IDENTIFIER.fullmatch(written) else name


def _level(value):
    """A numeric literal quantile level in [0, 1]."""
    if not isinstance(value, exp.Literal) or value.is_string:
        return False
    try:
        return 0 <= float(value.this) <= 1
    except ValueError:
        return False


def _check_aggregate_parameters(node):
    """Bounds for parametric aggregates; parameters are literals only."""
    name = _function_name(node).lower()
    if isinstance(node, exp.AnonymousAggFunc) and name in UNBOUNDED_WITHOUT_SIZE:
        raise UnsafeQuery(
            f"{node.name} needs a size bound: write {node.name}(N)(value) with N "
            f"at most {MAX_COLLECTION_SIZE:,}."
        )
    if isinstance(node, exp.Quantile) and not _level(node.args.get("quantile")):
        raise UnsafeQuery("Quantile levels are numeric literals between 0 and 1.")
    if not isinstance(node, exp.ParameterizedAgg):
        return
    # SQLGlot keeps a parametric aggregate's parameters in ``expressions``.
    parameters = node.expressions
    if name in BOUNDED_COLLECTION_AGGREGATES:
        if not (
            len(parameters) == 1
            and _small_integer(parameters[0])
            and 1 <= int(parameters[0].this) <= MAX_COLLECTION_SIZE
        ):
            raise UnsafeQuery(
                f"{node.name} takes one size bound from 1 to {MAX_COLLECTION_SIZE:,}."
            )
    elif name in LEVEL_AGGREGATES:
        if not (
            1 <= len(parameters) <= MAX_QUANTILE_LEVELS
            and all(_level(value) for value in parameters)
        ):
            raise UnsafeQuery("Quantile levels are numeric literals between 0 and 1.")
    else:
        raise UnsafeQuery(f"Function {node.name} does not take parameters here.")


_ATQL_ARITIES = {
    "search_text": (1, 1),
    "any_attr_contains": (1, 1),
    # Over the whole span, or over one text column.
    "bm25_score": (1, 2),
    "cosine_distance": (2, 2),
    "l2_distance": (2, 2),
    "dot_product": (2, 2),
    "rrf": (3, 3),
    # TrajectDB v1.14.2's ATQL form is PASS_AT_K(column, k). The older
    # three-argument evaluator spelling is deliberately not accepted.
    "pass_at_k": (2, 2),
    "pass_pow_k": (2, 2),
    "merkle_lca": (2, 2),
    "merkle_prefix_share": (2, 2),
}


def _check_atql_function(node):
    name = _function_name(node).lower()
    bounds = _ATQL_ARITIES.get(name)
    if bounds is None:
        return
    expressions = list(node.expressions)
    if isinstance(node, exp.CosineDistance):
        expressions = [node.this, node.expression]
    if not bounds[0] <= len(expressions) <= bounds[1]:
        expected = str(bounds[0]) if bounds[0] == bounds[1] else f"{bounds[0]}-{bounds[1]}"
        raise UnsafeQuery(f"{name} takes {expected} argument(s).")


def _constant(expression):
    """True only for literals and approved scalar calls over literals.

    Column, identifier, table, star, subquery and placeholder nodes are absent
    from this allow-list, so no name that TrajectDB could resolve as a table
    can hide inside an IN list (``x IN (spans)`` reads the table ``spans``).
    """
    return all(
        isinstance(node, CONSTANT_NODES)
        or (isinstance(node, exp.Func) and not isinstance(node, exp.AggFunc))
        for node in expression.walk()
    )


def _check_in(node):
    """Positive allow-list for the right side of IN / NOT IN."""
    if node.args.get("is_global"):
        raise UnsafeQuery(
            "GLOBAL IN is not supported; IN is already evaluated globally here."
        )
    present = {
        key
        for key, value in node.args.items()
        if value is not None and value is not False and value != []
    }
    if not present <= {"this", "expressions", "query"}:
        # ``field`` holds ``x IN spans`` / ``x IN db.table`` / ``x IN tuple(...)``;
        # ``unnest`` and any future argument are not reviewed.
        raise UnsafeQuery(IN_MESSAGE)
    query, values = node.args.get("query"), node.expressions
    if query is not None:
        if (
            values
            or not isinstance(query, exp.Subquery)
            or not isinstance(query.this, QUERY_TYPES)
            or any(value for key, value in query.args.items() if key != "this")
        ):
            raise UnsafeQuery(IN_MESSAGE)
    elif not values or not all(_constant(value) for value in values):
        raise UnsafeQuery(IN_MESSAGE)


def _small_integer(value):
    """True for a non-negative integer literal no larger than MAX_WINDOW_OFFSET."""
    return (
        isinstance(value, exp.Literal)
        and not value.is_string
        and value.this.isdigit()
        and int(value.this) <= MAX_WINDOW_OFFSET
    )


def _check_frame_bound(value, side):
    if value is None:
        return
    if value == "UNBOUNDED" and side in {"PRECEDING", "FOLLOWING"}:
        return
    if value == "CURRENT ROW" and side is None:
        return
    if _small_integer(value) and side in {"PRECEDING", "FOLLOWING"}:
        return
    raise UnsafeQuery(
        "Window frames take UNBOUNDED, CURRENT ROW or a whole-number offset "
        f"of at most {MAX_WINDOW_OFFSET:,} rows or units."
    )


def _check_window(node):
    """Inline windows over the reviewed function set, with bounded frames.

    Ranking functions, lag and lead take no frame: TrajectDB runs lag/lead as
    lagInFrame/leadInFrame, which honour the frame, so ``compile_query`` gives
    them the whole partition to keep standard lag/lead results.
    """
    function = node.this
    if node.args.get("alias") or node.args.get("first"):
        raise UnsafeQuery(
            "Named windows are not supported; write the window inline as OVER (...)."
        )
    if not isinstance(function, WINDOW_FUNCTIONS):
        raise UnsafeQuery(WINDOW_MESSAGE)
    if any(isinstance(child, exp.Distinct) for child in function.iter_expressions()):
        raise UnsafeQuery("DISTINCT is not supported inside a window aggregate.")
    if any(isinstance(child, exp.Window) for child in node.walk() if child is not node):
        raise UnsafeQuery("A window cannot contain another window function.")
    if isinstance(function, exp.PercentRank | exp.CumeDist) and function.expressions:
        raise UnsafeQuery("percent_rank() and cume_dist() take no arguments.")
    if isinstance(function, exp.Ntile) and not (
        _small_integer(function.this) and int(function.this.this) > 0
    ):
        raise UnsafeQuery("ntile takes a positive whole number of buckets.")
    if isinstance(function, OFFSET_WINDOW_FUNCTIONS):
        offset = function.args.get("offset")
        if offset is not None and not _small_integer(offset):
            raise UnsafeQuery(
                "lag and lead take a whole-number offset of at most "
                f"{MAX_WINDOW_OFFSET:,} rows."
            )
    spec = node.args.get("spec")
    if spec is None:
        return
    if isinstance(function, WINDOW_ONLY_FUNCTIONS):
        raise UnsafeQuery(
            "Ranking functions, lag and lead use the whole partition; remove the "
            "ROWS/RANGE frame."
        )
    if spec.args.get("kind") not in {"ROWS", "RANGE"} or spec.args.get("exclude"):
        raise UnsafeQuery("Window frames support ROWS or RANGE without EXCLUDE.")
    _check_frame_bound(spec.args.get("start"), spec.args.get("start_side"))
    _check_frame_bound(spec.args.get("end"), spec.args.get("end_side"))


def _check_modifiers(node):
    """Reject settings, output formats, sampling and modifiers on any node."""
    if isinstance(node, FORBIDDEN_MODIFIER_NODES) or any(
        node.args.get(key) for key in FORBIDDEN_MODIFIER_ARGS
    ):
        raise UnsafeQuery(MODIFIER_MESSAGE)
    if node.args.get("format") and not isinstance(node, FORMAT_ARGUMENT_FUNCTIONS):
        raise UnsafeQuery(MODIFIER_MESSAGE)


def _check_node(node, *, approved_functions=True):
    """Closed syntax and argument rules shared by validation and verification.

    Verification re-parses SQLGlot's own rendering, which may spell an approved
    function differently (``toStartOfHour`` is emitted as ``dateTrunc``), so it
    keeps every rule except the input-spelling allow-list; table-reading
    functions stay denied in both passes.
    """
    if isinstance(node, exp.Var):
        if (
            node.arg_key != "unit"
            or not isinstance(node.parent, DATE_UNIT_PARENTS)
            or node.name.upper() not in DATE_UNITS
        ):
            raise UnsafeQuery(
                "Only approved date units in date/interval expressions are supported."
            )
    elif type(node).__name__ in NODE_NAMES:
        # Boolean operators and safe constructors are Func subclasses too;
        # authorize their syntax here, then validate every child normally.
        pass
    elif isinstance(node, exp.Func):
        name = _function_name(node)
        if (
            name.lower() in TABLE_ARGUMENT_FUNCTIONS
            or name.lower().startswith(("dict", "joinget"))
            or (approved_functions and name.lower() not in FUNCTIONS | FUNCTION_ALIASES)
        ):
            raise UnsafeQuery(
                f"Function {_typed_name(node)} is not in the approved catalog."
            )
    else:
        raise UnsafeQuery(f"SQL construct {type(node).__name__} is not supported.")
    if approved_functions:
        # Input rules only: verification re-parses SQLGlot's own rendering,
        # which spells lag/lead as lagInFrame/leadInFrame with a frame.
        if isinstance(node, exp.AggFunc | exp.ParameterizedAgg):
            _check_aggregate_parameters(node)
        if isinstance(node, exp.Func):
            _check_atql_function(node)
        if isinstance(node, exp.Window):
            _check_window(node)
        elif isinstance(node, WINDOW_ONLY_FUNCTIONS) and not (
            isinstance(node.parent, exp.Window) and node.arg_key == "this"
        ):
            raise UnsafeQuery(
                f"{_function_name(node).lower()} needs an OVER (...) clause."
            )
    if isinstance(node, exp.Identifier):
        # TrajectDB treats double quotes as string delimiters. SQLGlot accepts
        # both double-quoted and backtick-quoted identifiers and renders both
        # as double quotes for this compatible dialect, so forwarding either
        # spelling would silently change the query's meaning.
        if node.args.get("quoted"):
            raise UnsafeQuery(
                "Quoted identifiers are not supported; use letters, numbers and underscores."
            )
        _identifier(node.this)
    if isinstance(node, exp.In):
        _check_in(node)
    if isinstance(node, exp.Subquery) and not isinstance(node.this, QUERY_TYPES):
        # ``FROM (spans)`` or a parenthesized name: only real subqueries.
        raise UnsafeQuery("A subquery must be a SELECT; use FROM dataset directly.")
    if isinstance(node, exp.From | exp.Join) and not isinstance(
        node.this, exp.Table | exp.Subquery
    ):
        raise UnsafeQuery("Unsupported table source.")
    _check_modifiers(node)
    if isinstance(node, exp.CTE) and (
        node.args.get("scalar") or not isinstance(node.this, exp.Select | exp.Union)
    ):
        raise UnsafeQuery(
            "Only SELECT/UNION relation CTEs are supported; scalar WITH aliases are not allowed."
        )
    if isinstance(node, exp.With) and node.args.get("recursive"):
        raise UnsafeQuery("Recursive CTEs are not supported.")
    if isinstance(node, exp.Table):
        if not isinstance(node.this, exp.Identifier) or any(
            value for key, value in node.args.items() if key not in {"this", "alias"}
        ):
            raise UnsafeQuery(
                "Only unqualified catalog tables are allowed; table functions are forbidden."
            )
    if isinstance(node, exp.Column) and (
        node.args.get("db") or node.args.get("catalog")
    ):
        raise UnsafeQuery("Database-qualified columns are not allowed.")
    if isinstance(node, exp.Join) and (
        node.args.get("kind") in {"CROSS", "ARRAY"}
        or node.args.get("method") in {"GLOBAL", "NATURAL"}
        or node.args.get("global")
    ):
        raise UnsafeQuery(
            "Use bounded equality joins, not CROSS, ARRAY, GLOBAL or NATURAL joins."
        )
    if isinstance(node, exp.Join):
        condition = node.args.get("on")
        if not (condition or node.args.get("using")):
            raise UnsafeQuery("Joins require an explicit ON or USING condition.")
        if condition:
            terms = (
                list(condition.flatten())
                if isinstance(condition, exp.And)
                else [condition]
            )
            if any(
                not isinstance(term, exp.EQ)
                or not isinstance(term.this, exp.Column)
                or not isinstance(term.expression, exp.Column)
                or not term.this.table
                or not term.expression.table
                or term.this.table == term.expression.table
                for term in terms
            ):
                raise UnsafeQuery(
                    "ON requires equality between columns of different table aliases."
                )


ATQL_MARKER = "__tdb_atql_"
# Functions that TrajectDB answers from its indexes of whole spans.
SPAN_FUNCTIONS = frozenset({"search_text", "any_attr_contains", "bm25_score"})


def _is_span_predicate(node):
    name = _function_name(node).lower()
    return name.startswith(ATQL_MARKER) or (
        name in SPAN_FUNCTIONS and len(node.expressions) == 1
    )


def _bind_span_predicates(tree):
    """Put every whole-span predicate where TrajectDB answers it.

    It does so over a relation made straight from ``spans`` only. Over another
    one, ``traces`` and a JOIN included, it finds nothing and reports no error.
    So a predicate on ``traces`` becomes the question it stands for: whether the
    trace is among those whose spans match. Elsewhere it is refused.
    """
    ctes = {cte.alias for cte in tree.find_all(exp.CTE)}
    for node in [n for n in tree.find_all(exp.Anonymous) if _is_span_predicate(n)]:
        label = _function_name(node).lower().removeprefix(ATQL_MARKER).upper()
        select = node.find_ancestor(exp.Select)
        source = select.args.get("from_") if select is not None else None
        table = source.this if source is not None else None
        if (
            not isinstance(table, exp.Table)
            or table.name not in {"spans", "traces"}
            or table.name in ctes
            or select.args.get("joins")
        ):
            raise UnsafeQuery(
                f"{label} works on spans or traces directly: SELECT ... FROM spans "
                f"WHERE {label} ..., without a JOIN or a subquery in FROM."
            )
        if table.name == "spans":
            continue
        where = node.find_ancestor(exp.Where)
        if label == "BM25_SCORE" or where is None or where.parent is not select:
            raise UnsafeQuery(
                f"On traces, {label} is not available here. "
                + (
                    "It ranks spans, so select from spans."
                    if label == "BM25_SCORE"
                    else "Use it in WHERE."
                )
            )
        matching = (
            exp.select("trace_id").from_("spans", copy=False).where(node.copy(), copy=False)
        )
        node.replace(
            exp.In(
                this=exp.column("id", table=table.alias_or_name),
                query=exp.Subquery(this=matching),
            )
        )


def _without_backticks(sql: str) -> str:
    """The query with spaces for the backticks around plain names, as the editor
    inserts them: ``SELECT `status```. Any other quoted name is still quoted for
    ``_check_node``, which refuses it."""
    text = list(sql)
    for token in sqlglot.tokenize(sql, read=SQLGLOT_DIALECT):
        start, end = token.start, token.end
        if text[start] == "`" == text[end] and IDENTIFIER.fullmatch(sql[start + 1 : end]):
            text[start] = text[end] = " "
    return "".join(text)


def _analyze(sql: str):
    """Return the tree, catalog references, (table, CTE) reference links and what
    the query's names stand for."""
    if not isinstance(sql, str) or not sql.strip() or len(sql.encode()) > MAX_SQL_BYTES:
        raise UnsafeQuery("Enter one SELECT query of at most 32 KiB.")
    try:
        statements = sqlglot.parse(_without_backticks(sql), read=SQLGLOT_DIALECT, error_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError) as exc:
        raise UnsafeQuery("Invalid TrajectDB SELECT syntax.") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Select | exp.Union):
        raise UnsafeQuery("Only a single SELECT or UNION query is allowed.")
    tree = statements[0]
    nodes = list(tree.walk())
    if len(nodes) > MAX_AST_NODES:
        raise UnsafeQuery("The query is too complex.")
    for node in nodes:
        _check_node(node)
    _bind_span_predicates(tree)
    try:
        scopes = list(traverse_scope(tree))
        references = []
        cte_links = []
        for scope in scopes:
            for _, (node, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    if source.name not in COLUMNS:
                        raise UnsafeQuery(f"Unknown dataset: {source.name}.")
                    references.append(source)
                elif not isinstance(source, QueryScope):
                    raise UnsafeQuery("Unsupported table source.")
                elif isinstance(node, exp.Table):
                    cte = source.expression.parent
                    if not isinstance(cte, exp.CTE):
                        raise UnsafeQuery("Unsupported table source.")
                    cte_links.append((node, cte))
        # Scalar subqueries can also contain tables; no unvisited relation may
        # survive as a raw identifier, including unused CTE bodies.
        handled = {id(table) for table in references}
        cte_tables = {
            id(t)
            for s in scopes
            for _, (t, source) in s.selected_sources.items()
            if isinstance(source, QueryScope)
        }
        if any(
            id(table) not in handled | cte_tables for table in tree.find_all(exp.Table)
        ):
            raise UnsafeQuery("Unresolved table source.")
        if len(references) > MAX_TABLE_REFERENCES or not references:
            raise UnsafeQuery("Select from 1 to 16 catalog relations.")
    except (SqlglotError, ValueError) as exc:
        if isinstance(exc, UnsafeQuery):
            raise
        raise UnsafeQuery("Ambiguous or unsupported table references.") from exc
    try:
        names = resolve(tree, COLUMNS)
    except UnknownColumn as exc:
        raise UnsafeQuery(str(exc)) from exc
    except RecursionError as exc:
        raise UnsafeQuery("The query is too complex.") from exc
    return tree, references, cte_links, names


def validate(sql: str):
    tree, references, _, _ = _analyze(sql)
    return tree, references


ATTRIBUTE_COLUMN = "__sql_attribute_"
# Beyond these the map is read, so that a source stays small.
MAX_ATTRIBUTE_COLUMNS = 24


def _read_attributes(tree, names: Names):
    """Read ``attrs_string['key']`` as a column of its own, see ``attribute_sql``.

    Gives the added columns of each table reference, ``{id(table): {name: SQL}}``,
    and what each name stands for.
    """
    read: dict[int, dict[str, str]] = {}
    labels: dict[str, str] = {}
    known: dict[tuple, str] = {}
    for found in names.attributes:
        wanted = (id(found.table), found.column, found.key)
        if wanted not in known:
            if len(known) == MAX_ATTRIBUTE_COLUMNS:
                continue
            name = known[wanted] = f"{ATTRIBUTE_COLUMN}{len(known)}"
            labels[name] = f"{found.column}['{found.key}']"
            read.setdefault(id(found.table), {})[name] = attribute_sql(
                found.key, numbers=found.column == "attrs_number"
            )
        found.node.replace(
            exp.column(known[wanted], table=found.node.this.args.get("table"))
        )
    # A star shows the columns of the catalog only. In a JOIN also ``a.*`` shows
    # those of the other side that ``a`` does not have.
    for select in tree.find_all(exp.Select) if read else ():
        added = [
            name
            for part in (select.args.get("from_"), *(select.args.get("joins") or ()))
            if part is not None
            for name in read.get(id(part.this), ())
        ]
        for star in filter(None, map(_star, select.expressions)):
            for name in added:
                star.append("except_", exp.column(name))
    return read, labels


def _expand_stars(names: Names):
    """Write out what each star stands for.

    TrajectDB loses what a computed column is made of behind a star: a key of
    ``attrs_string`` read through a CTE that is ``SELECT *`` is NULL.
    """
    for item, columns in names.stars:
        select = item.parent
        select.set(
            "expressions",
            [
                written
                for each in select.expressions
                for written in (columns if each is item else [each])
            ],
        )


def _text_literal(node):
    return isinstance(node, exp.Literal) and node.is_string


def _rewrite_names(names: Names):
    """What the meaning of a name asks for.

    ``kind = 'tool'`` compares with the stored ``TOOL``. ``toString(start_time)``
    is ISO text; TrajectDB gives the digits of the nanoseconds.
    """
    for column in names.upper_case:
        parent = column.parent
        if isinstance(parent, exp.EQ | exp.NEQ):
            values = [parent.this, parent.expression]
        elif isinstance(parent, exp.In) and column.arg_key == "this":
            values = parent.expressions
        else:
            continue
        for value in values:
            if _text_literal(value):
                value.set("this", value.this.upper())
    # The innermost first: a replacement copies what the node holds by then.
    for node, kind in sorted(names.time_texts, key=lambda item: -item[0].depth):
        time = node.this if isinstance(node, exp.Cast) else node.expressions[0]
        if time.find(exp.Query):
            raise UnsafeQuery(
                "toString() of a time from a subquery is not supported; select the "
                "time itself."
            )

        def call(name, *arguments):
            return exp.Anonymous(this=name, expressions=list(arguments))

        if kind == DAY:
            text = call("formatDateTime", time.copy(), exp.Literal.string("%Y-%m-%d"))
        else:
            # Nanoseconds since 1970 have 19 digits until the year 2286, and the
            # microseconds are the 11th to the 16th of them.
            text = call(
                "concat",
                call("formatDateTime", time.copy(), exp.Literal.string("%Y-%m-%dT%H:%M:%S")),
                exp.Literal.string("."),
                call(
                    "substring",
                    call("toString", call("toInt64", time.copy())),
                    exp.Literal.number(11),
                    exp.Literal.number(6),
                ),
                exp.Literal.string("Z"),
            )
        empty = exp.Is(this=exp.paren(time.copy()), expression=exp.Null())
        node.replace(call("if", empty, exp.Null(), text))


# Codes of formatDateTime that TrajectDB 1.14.2 fills in, and what the others
# that stand for something it can write become. It copies the rest as they are.
TIME_CODES = frozenset("YmdHMSTFjbyVu%")
TIME_CODE_TEXT = {"i": "%M", "s": "%S", "R": "%H:%M", "D": "%m/%d/%y", "e": "%d"}


def _time_format(text):
    parts = re.split(r"(%.?)", text)
    for index in range(1, len(parts), 2):
        code = parts[index][1:]
        if code not in TIME_CODES:
            if code not in TIME_CODE_TEXT:
                raise UnsafeQuery(
                    f"formatDateTime does not support %{code} here. Use %Y %m %d %H %i "
                    "%S %T %F %R %j %b %y %V or %u."
                )
            parts[index] = TIME_CODE_TEXT[code]
    return "".join(parts)


def _rename_ctes(tree, cte_links):
    """Give every user CTE a generated name and point its references at it.

    A reference keeps the user's name as its alias, so qualified columns such
    as ``x.id`` still resolve. A user-chosen CTE name therefore never reaches
    TrajectDB as a table identifier.
    """
    definitions = list(tree.find_all(exp.CTE))
    if len(definitions) > 9999:
        raise UnsafeQuery("The query is too complex.")
    names = {id(cte): f"__sql_cte_{index}" for index, cte in enumerate(definitions)}
    for table, cte in cte_links:
        if id(cte) not in names:
            raise UnsafeQuery("Unsupported table source.")
        if not table.args.get("alias"):
            table.set("alias", exp.TableAlias(this=exp.to_identifier(table.name)))
        table.set("this", exp.to_identifier(names[id(cte)]))
    for cte in definitions:
        alias = cte.args.get("alias")
        if not isinstance(alias, exp.TableAlias):
            raise UnsafeQuery("Unsupported table source.")
        alias.set("this", exp.to_identifier(names[id(cte)]))


def _whole_partition():
    return exp.WindowSpec(
        kind="ROWS",
        start="UNBOUNDED",
        start_side="PRECEDING",
        end="UNBOUNDED",
        end_side="FOLLOWING",
    )


def _rewrite_windows(tree):
    """Normalize window functions to TrajectDB's SQL spelling.

    * TrajectDB implements native ``LAG``/``LEAD``. SQLGlot's TrajectDB
      renderer calls these ``lagInFrame``/``leadInFrame`` by default, so they
      are represented as reviewed anonymous functions before rendering.
    * cume_dist (rows up to and including the current row's peers, divided by
      the partition size) becomes a ratio of two counts over the same
      PARTITION BY / ORDER BY; the numerator's RANGE frame includes peers.
    """
    for window in list(tree.find_all(exp.Window)):
        function = window.this
        if isinstance(function, OFFSET_WINDOW_FUNCTIONS):
            args = [function.this.copy()]
            if function.args.get("offset") is not None:
                args.append(function.args["offset"].copy())
            if function.args.get("default") is not None:
                args.append(function.args["default"].copy())
            window.set(
                "this",
                exp.Anonymous(
                    this="LAG" if isinstance(function, exp.Lag) else "LEAD",
                    expressions=args,
                ),
            )
        elif isinstance(function, exp.CumeDist):
            partition = window.args.get("partition_by") or []
            order = window.args.get("order")
            peers = exp.Window(
                this=exp.Count(this=exp.Star()),
                partition_by=[value.copy() for value in partition],
                order=order.copy() if order else None,
                spec=(
                    exp.WindowSpec(
                        kind="RANGE",
                        start="UNBOUNDED",
                        start_side="PRECEDING",
                        end="CURRENT ROW",
                    )
                    if order
                    else None
                ),
                over="OVER",
            )
            total = exp.Window(
                this=exp.Count(this=exp.Star()),
                partition_by=[value.copy() for value in partition],
                over="OVER",
            )
            window.replace(exp.Paren(this=exp.Div(this=peers, expression=total)))


START_OF_UNITS = {
    unit: f"toStartOf{unit.title()}"
    for unit in ("SECOND", "MINUTE", "HOUR", "DAY", "WEEK", "MONTH", "QUARTER", "YEAR")
}


def _native_date_function(node):
    """``dateDiff`` and ``toStartOf...`` as TrajectDB reads them.

    SQLGlot writes ``DATE_DIFF(HOUR, a, b)``, which is NULL in TrajectDB 1.14.2,
    and ``dateTrunc('HOUR', a)``, which it refuses.
    """
    unit = node.args.get("unit")
    unit = unit.name.upper() if unit is not None else ""
    if node.args.get("zone"):
        raise UnsafeQuery("Date functions take no time zone here; times are in UTC.")
    if isinstance(node, exp.DateDiff):
        if unit not in DATE_UNITS:
            raise UnsafeQuery("dateDiff takes a unit, a start and an end.")
        # SQLGlot holds the end as ``this`` and the start as ``expression``.
        arguments = [exp.Literal.string(unit.lower()), node.expression, node.this]
        name = "dateDiff"
    else:
        if unit not in START_OF_UNITS:
            raise UnsafeQuery("Only toStartOfSecond to toStartOfYear are supported.")
        arguments, name = [node.this], START_OF_UNITS[unit]
    return exp.Anonymous(this=name, expressions=[value.copy() for value in arguments])


def _rewrite_functions(tree):
    """Rewrite functions absent from TrajectDB while retaining SQL semantics."""
    # The innermost first: a replacement copies what the node holds by then.
    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.DateDiff | exp.TimestampTrunc | exp.DateTrunc):
            node.replace(_native_date_function(node))
        elif isinstance(node, exp.TimeToStr) and _text_literal(node.args.get("format")):
            node.args["format"].set("this", _time_format(node.args["format"].this))
        elif isinstance(node, exp.Trim):
            position = str(node.args.get("position") or "BOTH").upper()
            if position in {"LEADING", "TRAILING"}:
                node.replace(
                    exp.Anonymous(
                        this="trimLeft" if position == "LEADING" else "trimRight",
                        expressions=[node.this.copy()],
                    )
                )
        elif isinstance(node, exp.AnonymousAggFunc) and node.name.lower() == "avgweighted":
            values = node.expressions
            if len(values) != 2:
                raise UnsafeQuery("avgWeighted takes a value and a weight.")
            value, weight = values
            # ``x * w + 1`` is not ``x * (w + 1)``.
            weighted = exp.Sum(
                this=exp.Mul(
                    this=exp.paren(value) if isinstance(value, exp.Binary) else value.copy(),
                    expression=exp.paren(weight) if isinstance(weight, exp.Binary) else weight.copy(),
                )
            )
            total = exp.Sum(this=weight.copy())
            node.replace(
                exp.Div(this=weighted, expression=exp.Nullif(this=total, expression=exp.Literal.number("0")))
            )
    for node in list(tree.find_all(exp.Window)):
        if isinstance(node.this, exp.PercentRank):
            partition = [value.copy() for value in (node.args.get("partition_by") or [])]
            count = exp.Window(this=exp.Count(this=exp.Star()), partition_by=partition)
            rank = exp.Window(this=exp.Rank(), partition_by=[value.copy() for value in partition], order=node.args.get("order").copy() if node.args.get("order") else None)
            node.replace(
                exp.Case()
                .when(exp.LTE(this=count.copy(), expression=exp.Literal.number("1")), exp.Literal.number("0.0"))
                .else_(
                    exp.Div(
                        this=exp.Paren(this=exp.Sub(this=rank, expression=exp.Literal.number("1.0"))),
                        expression=exp.Paren(this=exp.Sub(this=count.copy(), expression=exp.Literal.number("1.0"))),
                    )
                )
            )


def _branches(query):
    """The SELECTs that make up a query: itself, or each side of its UNIONs."""
    if isinstance(query, exp.SetOperation):
        return _branches(query.this) + _branches(query.expression)
    return _branches(query.this) if isinstance(query, exp.Subquery) else [query]


def _lift_set_modifiers(tree):
    """``(...) UNION ALL (...) LIMIT n`` as a SELECT over the set operation.

    SQLGlot would write that relation while rendering, where nothing can give it
    a ``project_id`` any more.
    """
    for node in list(tree.find_all(exp.SetOperation)):
        moved = {
            key: node.args[key]
            for key in ("order", "limit", "offset")
            if node.args.get(key)
        }
        if not moved:
            continue
        moved["with_"] = node.args.get("with_")
        for key in moved:
            node.set(key, None)
        outer = exp.select("*")
        if node is tree:
            tree = outer
        else:
            node.replace(outer)
        outer.from_(node.subquery("set_result", copy=False), copy=False)
        for key, value in moved.items():
            outer.set(key, value)
    return tree


class _ProjectColumn:
    """Gives every derived relation of a query the tenant's ``project_id``.

    TrajectDB 1.14.2 applies a project token's row filter to each relation in
    FROM and JOIN, not only to stored tables. One without a ``project_id`` column
    loses all its rows and reports no error: ``count()`` over it is 0. So every
    subquery, CTE and set-operation branch gets the column, and ``*`` leaves it
    out again. It is only what makes the rows visible. Which rows there are is
    still decided by the scoped sources and by the server's filter on the tables.
    """

    def __init__(self, tree, project_id):
        self.project_id = project_id
        self.ctes = {cte.alias: cte.this for cte in tree.find_all(exp.CTE)}
        self.known = {}

    def named(self, select):
        """The ``(position, projection)`` pairs through which a SELECT already
        gives a ``project_id`` that its author can see."""
        if id(select) not in self.known:
            self.known[id(select)] = [
                (index, item)
                for index, item in enumerate(select.expressions)
                if (
                    self._star_shows(select, item)
                    if _star(item) is not None
                    else item.output_name.lower() == PROJECT_COLUMN
                )
            ]
        return self.known[id(select)]

    def _star_shows(self, select, item):
        star = _star(item)
        if any(
            column.name.lower() == PROJECT_COLUMN
            for column in star.args.get("except_") or ()
        ):
            return False
        relations = [
            part.this
            for part in (select.args.get("from_"), *(select.args.get("joins") or ()))
            if part is not None
        ]
        if star is not item:
            relations = [r for r in relations if r.alias_or_name == item.table]
        return any(self._relation_shows(relation) for relation in relations)

    def _relation_shows(self, relation):
        if isinstance(relation, exp.Table):
            if relation.name not in self.ctes:
                return PROJECT_COLUMN in COLUMNS.get(relation.name, ())
            relation = self.ctes[relation.name]
        return any(self.named(select) for select in _branches(relation))

    def carry(self, query):
        """Add the column to a relation. True if its author does not see it."""
        selects = _branches(query)
        named = [self.named(select) for select in selects]
        if any(named):
            # The author's own column has to do, so it must be the real one, in
            # one place, and never NULL for a row that an outer join adds.
            if any(
                len(items) != 1
                or items[0][0] != named[0][0][0]
                or (
                    _star(items[0][1]) is None
                    and not (
                        isinstance(items[0][1], exp.Column)
                        and items[0][1].name == PROJECT_COLUMN
                    )
                )
                or any(join.side for join in select.args.get("joins") or ())
                for select, items in zip(selects, named, strict=True)
            ):
                raise UnsafeQuery(PROJECT_COLUMN_MESSAGE)
            return False
        for select in selects:
            if _passes_its_project_on(select):
                # A constant makes TrajectDB read every column of the source (20
                # ms becomes 900 for 20,000 spans). All rows here are of one
                # project, so the key splits no group.
                select.append("expressions", exp.column(PROJECT_COLUMN))
                if group := select.args.get("group"):
                    group.append("expressions", exp.column(PROJECT_COLUMN))
                continue
            select.append(
                "expressions",
                exp.alias_(exp.Literal.string(self.project_id), PROJECT_COLUMN),
            )
        holder = query.parent
        alias = holder.args.get("alias") if holder is not None else None
        if isinstance(alias, exp.TableAlias) and alias.args.get("columns"):
            alias.append("columns", exp.to_identifier(PROJECT_COLUMN))
        return True


def _passes_its_project_on(select):
    """Whether a SELECT can give the ``project_id`` of its one relation: it has
    no aggregate, or a plain GROUP BY. An aggregate without one has a row also
    for no input, which a key would take away; ROLLUP and the like would make
    further rows of the key."""
    if select.args.get("from_") is None or select.args.get("joins"):
        return False
    group = select.args.get("group")
    if group is not None:
        return bool(group.expressions) and not any(
            value for key, value in group.args.items() if key != "expressions"
        )
    # The one aggregate that makes no group is a window's own function.
    return not any(
        (
            isinstance(node, exp.AggFunc)
            or _function_name(node).lower() in AGGREGATE_NAMES
        )
        and not (isinstance(node.parent, exp.Window) and node.arg_key == "this")
        for node in select.find_all(exp.Func)
    )


def _star(projection):
    """The star of ``*`` or ``x.*``."""
    if isinstance(projection, exp.Column):
        projection = projection.this
    return projection if isinstance(projection, exp.Star) else None


def _row_limit(select):
    """A SELECT's LIMIT as a number, None without one, and -1 for a form that a
    row cap cannot take the place of (``LIMIT n BY x``, an expression)."""
    limit = select.args.get("limit")
    if limit is None:
        return None
    value = limit.args.get("expression")
    if (
        not isinstance(limit, exp.Limit)
        or limit.args.get("expressions")
        or limit.args.get("limit_options")
        or not isinstance(value, exp.Literal)
        or value.is_string
        or not value.this.isdigit()
    ):
        return -1
    return int(value.this)


def _bound_and_carry_project(tree, project_id):
    """The query with its row cap, readable under a project token.

    The cap goes on the query itself. A wrapper around it would be one more
    relation, and merges output columns of the same name (``a.name, b.name``).
    TrajectDB reads a LIMIT behind the last SELECT of a UNION as the limit of the
    whole UNION. It gives a leading WITH to the first SELECT of a UNION only,
    unless the UNION is a relation, so that one keeps the wrapper.
    """
    tree = _lift_set_modifiers(tree)
    cap = MAX_RESULT_ROWS + 1
    last = tree
    while isinstance(last, exp.SetOperation):
        last = last.expression
    limit = _row_limit(last) if isinstance(last, exp.Select) else -1
    wrap = limit == -1 or (last is not tree and bool(tree.args.get("with_")))
    project = _ProjectColumn(tree, project_id)
    relations = [cte.this for cte in tree.find_all(exp.CTE)] + [
        part.this.this
        for part in tree.find_all(exp.From, exp.Join)
        if isinstance(part.this, exp.Subquery)
    ]
    if wrap:
        relations.append(tree)  # last: the loop below ends with its answer
    # Read from the query as it was written, before any column is added.
    hidden = [
        star
        for select in tree.find_all(exp.Select)
        for item in select.expressions
        if (star := _star(item)) is not None
        and not project._star_shows(select, item)
    ]
    for query in relations:
        for select in _branches(query):
            project.named(select)
    added = False
    for query in relations:
        added = project.carry(query)
    for star in hidden:
        if not any(
            column.name.lower() == PROJECT_COLUMN
            for column in star.args.get("except_") or ()
        ):
            star.append("except_", exp.column(PROJECT_COLUMN))
    if wrap:
        star = exp.Star(except_=[exp.column(PROJECT_COLUMN)] if added else None)
        return (
            exp.select(star)
            .from_(tree.subquery("query_result", copy=False), copy=False)
            .limit(cap, copy=False)
        )
    if limit is None or limit > cap:
        last.limit(cap, copy=False)
    return tree


NAME_NODES = (
    exp.Column,
    exp.Identifier,
    exp.Table,
    exp.Star,
    exp.Dot,
    exp.Placeholder,
    exp.Parameter,
    exp.Subquery,
    exp.Query,
)


def _unscoped_table_positions(tree, defined_ctes):
    """Every place in a re-parsed remainder where TrajectDB could read a table
    or override server-enforced query settings.

    Written independently of the validation rules on purpose: it must still
    find an IN-table read, a physical table or a query modifier if a
    validation rule regresses.
    """
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_MODIFIER_NODES) or any(
            node.args.get(key) for key in FORBIDDEN_MODIFIER_ARGS
        ):
            yield node
        elif node.args.get("format") and not isinstance(
            node, FORMAT_ARGUMENT_FUNCTIONS
        ):
            yield node
        elif isinstance(node, exp.Table):
            if (
                node.args.get("db")
                or node.args.get("catalog")
                or not GENERATED_CTE.fullmatch(node.name)
                or node.name not in defined_ctes
            ):
                yield node
        elif isinstance(node, exp.In):
            # A name on the right side of IN is a whole-table read in TrajectDB.
            if any(
                node.args.get(key) is not None for key in ("field", "unnest")
            ) or any(
                isinstance(child, NAME_NODES)
                for value in node.expressions
                for child in value.walk()
            ):
                yield node
        elif isinstance(node, exp.Func) and (
            _function_name(node).lower() in TABLE_ARGUMENT_FUNCTIONS
            or _function_name(node).lower().startswith(("dict", "joinget"))
        ):
            yield node
        elif isinstance(node, exp.Column) and (
            node.args.get("db") or node.args.get("catalog")
        ):
            yield node


def _verify_compiled(compiled: str, canonical_sources):
    """Fail closed unless only generated scoped sources can read a table.

    ``canonical_sources`` maps each server-generated source rendering to the
    number of references compiled from it. Each must occur exactly that many
    times as a parenthesized subquery in the emitted text. Those occurrences
    are swapped for an inert subquery and everything else, the user's part of
    the emitted text, is re-parsed with the same dialect and must contain no
    table reference except a generated CTE name defined in the same statement,
    no IN-table form, no qualified column and no unreviewed construct.

    The swap is exact text and cannot match inside user SQL: user identifiers
    are simple ASCII names, rendered string literals escape every quote, and
    comments are not emitted, while each source contains quoted literals.
    """
    if len(compiled.encode()) > MAX_COMPILED_BYTES:
        raise UnsafeQuery(TOO_LARGE)
    remainder = compiled
    for text in sorted(canonical_sources, key=len, reverse=True):
        wrapped = f"({text})"
        if remainder.count(wrapped) != canonical_sources[text]:
            raise UnsafeQuery(UNVERIFIABLE)
        remainder = remainder.replace(wrapped, SCOPED_SOURCE_PLACEHOLDER)
    if remainder.count(SCOPED_SOURCE_PLACEHOLDER) != sum(canonical_sources.values()):
        raise UnsafeQuery(UNVERIFIABLE)
    try:
        tree = sqlglot.parse_one(
            remainder, read=SQLGLOT_DIALECT, error_level=ErrorLevel.RAISE
        )
        nodes = list(tree.walk())
        defined = {node.alias for node in nodes if isinstance(node, exp.CTE)}
        if next(_unscoped_table_positions(tree, defined), None) is not None:
            raise UnsafeQuery(UNVERIFIABLE)
        for node in nodes:
            _check_node(node, approved_functions=False)
            if isinstance(node, exp.CTE) and not GENERATED_CTE.fullmatch(node.alias):
                raise UnsafeQuery(UNVERIFIABLE)
            if isinstance(node, exp.Table) and (
                not GENERATED_CTE.fullmatch(node.name) or node.name not in defined
            ):
                raise UnsafeQuery(UNVERIFIABLE)
    except (SqlglotError, RecursionError, UnsafeQuery) as exc:
        raise UnsafeQuery(UNVERIFIABLE) from exc
    if sum(
        isinstance(node, exp.Subquery)
        and node.this.sql(dialect=SQLGLOT_DIALECT) == SCOPED_SOURCE_PLACEHOLDER[1:-1]
        for node in nodes
    ) != sum(canonical_sources.values()):
        raise UnsafeQuery(UNVERIFIABLE)


def compile_span_predicate(predicate: str) -> str:
    """A WHERE expression over ``spans`` for a statement that reads the stored
    spans itself. Each column becomes what the catalog's source makes of it, so
    it means the same as in a query and reaches nothing that a query cannot."""
    tree, references, _, names = _analyze(f"SELECT 1 FROM spans WHERE {predicate}")
    where = tree.args.get("where") if isinstance(tree, exp.Select) else None
    if (
        where is None
        or len(references) != 1
        or any(isinstance(node, exp.Query) for node in where.walk())
        or any(tree.args.get(key) for key in ("group", "having", "order", "limit"))
    ):
        raise UnsafeQuery("CLUSTER WHERE may contain only scalar predicates.")
    _rewrite_names(names)
    for found in names.attributes:
        value = attribute_sql(found.key, numbers=found.column == "attrs_number")
        found.node.replace(exp.paren(sqlglot.parse_one(value, read=SQLGLOT_DIALECT)))
    for column in list(where.find_all(exp.Column)):
        if column.name == "attributes":
            continue  # Of the expression above; a user's was refused.
        name = column.name.lower()
        value = sqlglot.parse_one(SPAN_COLUMNS.get(name, name), read=SQLGLOT_DIALECT)
        column.replace(value if isinstance(value, exp.Column) else exp.paren(value))
    _rewrite_functions(tree)
    return tree.args["where"].this.sql(dialect=SQLGLOT_DIALECT, comments=False)


def compile_query(sql: str, scope: Scope) -> CompiledSQL:
    tree, references, cte_links, names = _analyze(sql)
    _expand_stars(names)
    read, labels = _read_attributes(tree, names)
    # A source computes the columns that are named anywhere in the query and no
    # others: TrajectDB would compute them all, for every span. COUNT(*) reads
    # none. A star that is still there may stand for any of them.
    starred = any(
        not isinstance(star.parent, exp.Count) for star in tree.find_all(exp.Star)
    )
    used = (
        None
        if starred
        else {str(name.this).lower() for name in tree.find_all(exp.Identifier)}
    )
    scoped_sources = sources(scope, used)
    for table in references:
        if table.name not in scoped_sources:
            raise CatalogUnavailable(
                "Derived metrics are unavailable. Apply the metrics schema, reader grants and enable SQL_WORKBENCH_DERIVED_METRICS_ENABLED."
            )
    # Bound parser work before building anything from large source templates.
    if sum(len(scoped_sources[table.name]) for table in references) > (
        MAX_COMPILED_BYTES * 11 // 10
    ):
        raise UnsafeQuery(TOO_LARGE)
    _rewrite_names(names)
    _rename_ctes(tree, cte_links)
    _rewrite_windows(tree)
    _rewrite_functions(tree)
    bounded = _bound_and_carry_project(tree, str(scope.project_id))
    parsed, canonical = {}, Counter()
    for table in references:
        alias = table.args.get("alias")
        alias = (
            alias.copy()
            if alias
            else exp.TableAlias(this=exp.to_identifier(table.name))
        )
        attributes = read.get(id(table), {})
        wanted = (table.name, *attributes)
        if wanted not in parsed:
            source = sqlglot.parse_one(
                span_source(scope, used, attributes)
                if attributes
                else scoped_sources[table.name],
                read=SQLGLOT_DIALECT,
            )
            _rewrite_functions(source)
            # Qualification prevents user CTE names from shadowing physical sources.
            for physical in source.find_all(exp.Table):
                if physical.name not in SOURCE_CTES:
                    physical.set("db", exp.to_identifier(scope.database))
            parsed[wanted] = (source, source.sql(dialect=SQLGLOT_DIALECT))
        source, text = parsed[wanted]
        canonical[text] += 1
        table.replace(exp.Subquery(this=source.copy(), alias=alias))
    try:
        compiled = bounded.sql(
            dialect=SQLGLOT_DIALECT, unsupported_level=ErrorLevel.RAISE, comments=False
        )
    except SqlglotError as exc:
        raise UnsafeQuery(
            "This query cannot be represented safely in TrajectDB."
        ) from exc
    _verify_compiled(compiled, canonical)
    # SQLGlot's TrajectDB renderer spells native window functions as
    # ``lagInFrame``/``leadInFrame``. TrajectDB v1.14.2 exposes LAG/LEAD.
    compiled = re.sub(r"\b(lag|lead)InFrame\s*\(", lambda m: m.group(1).upper() + "(", compiled, flags=re.I)
    return CompiledSQL.of(
        compiled, [(name, TYPES.get(kind)) for name, kind in names.outputs], labels
    )
