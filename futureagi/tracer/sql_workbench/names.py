"""Which column every name in a query stands for.

TrajectDB answers NULL for a column that does not exist, so ``SELECT modle``
would succeed with an empty column and ``WHERE modle = 'x'`` would find nothing.
It also sends most times as integers of nanoseconds, often under the type
``Int64`` or ``String``. Both need the same thing: every name resolved through
subqueries, CTEs, aliases and stars to a column of the catalog.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace

from sqlglot import exp

# How TrajectDB holds a time. The times of spans are integers of nanoseconds,
# and what a date function gives is too. The curated tables hold a clock text.
NANOSECONDS = "nanoseconds"
CLOCK = "clock"
# A day is ``2026-12-30``, but the integer of its midnight once it has passed
# through a subquery.
DAY = "day"
LIST = "list of times"
TIME_TYPE = "DateTime64(9, 'UTC')"
TYPES = {
    NANOSECONDS: TIME_TYPE,
    CLOCK: TIME_TYPE,
    DAY: "Date",
    LIST: f"Array({TIME_TYPE})",
}
SPAN_TIMES = frozenset(
    {("spans", "start_time"), ("spans", "end_time"), ("traces", "created_at")}
)
MAX_COLUMNS = 2_000
# Every dataset also gives its project, though the catalog does not list it.
PROJECT_COLUMN = "project_id"
ATTRIBUTE_MAPS = frozenset({"attrs_string", "attrs_number"})
# Stored in upper case, and compared exactly by TrajectDB.
UPPER_CASE_COLUMNS = frozenset({("spans", "kind"), ("spans", "status")})


class UnknownColumn(ValueError):
    pass


@dataclass(frozen=True)
class Relation:
    """The columns of something in FROM, in order: ``(name, kind of time)``."""

    columns: tuple[tuple[str, str | None], ...]
    dataset: str | None = None
    # The reference in FROM, if it is one to a dataset.
    table: exp.Table | None = None

    def find(self, name: str) -> tuple[bool, str | None]:
        # TrajectDB reads a column name in any case.
        for column, kind in self.columns:
            if column.lower() == name.lower():
                return True, kind
        return self.dataset is not None and name.lower() == PROJECT_COLUMN, None


@dataclass
class _Scope:
    relations: dict[str, Relation]
    aliases: dict[str, exp.Expression]
    outer: _Scope | None = None
    # Each alias once: a chain of them would double the work with every link.
    # One that is still being resolved stands for no time.
    kinds: dict[str, str | None] = field(default_factory=dict)


@dataclass
class Names:
    """What a query's names say about it."""

    outputs: tuple[tuple[str, str | None], ...] = ()
    # Columns whose literals are compared in upper case.
    upper_case: list[exp.Column] = field(default_factory=list)
    # ``toString(time)`` calls: the text would be the integer's digits.
    time_texts: list[tuple[exp.Expression, str]] = field(default_factory=list)
    # Each ``*`` or ``x.*`` and the columns it stands for.
    stars: list[tuple[exp.Expression, list[exp.Column]]] = field(default_factory=list)
    # ``attrs_string['key']`` read straight from a dataset.
    attributes: list[Attribute] = field(default_factory=list)


@dataclass(frozen=True)
class Attribute:
    node: exp.Bracket
    column: str
    key: str
    table: exp.Table


# Functions that give one of their arguments back, by where those stand.
_FIRST = frozenset(
    """
min max any anylast minif maxif anyif argmin argmax argminif argmaxif lag lead
median quantile quantileexact quantiletdigest avg avgif
""".split()
)
_ANY_ARGUMENT = frozenset({"greatest", "least", "coalesce", "ifnull"})
_TO_TIME = frozenset(
    """
now todatetime todatetime64 tostartofminute tostartoffiveminutes
tostartoffifteenminutes tostartofinterval tostartofhour tostartofday
tostartofweek tostartofmonth
""".split()
)
_FIRST_NODES = (
    exp.Min,
    exp.Max,
    exp.AnyValue,
    exp.ArgMin,
    exp.ArgMax,
    exp.FirstValue,
    exp.LastValue,
    exp.Lag,
    exp.Lead,
    exp.Avg,
    exp.Median,
    exp.Quantile,
    exp.ApproxQuantile,
    exp.Nullif,
    exp.Paren,
    exp.Alias,
    exp.Window,
    exp.Filter,
)


def _together(*kinds: str | None) -> str | None:
    """The kind of a value that is one of several."""
    found = {kind for kind in kinds if kind}
    if len(found) > 1:
        return None if LIST in found else CLOCK
    return found.pop() if found else None


def _function(node: exp.Expression) -> str:
    return str(node.name).lower()


class _Resolver:
    def __init__(self, datasets: Mapping[str, Mapping[str, str]]):
        self.names = Names()
        self.answers: dict[int, Relation] = {}
        self.datasets = {
            dataset: Relation(
                tuple(
                    (
                        name,
                        None
                        if "DateTime" not in kind
                        else NANOSECONDS
                        if (dataset, name) in SPAN_TIMES
                        else CLOCK,
                    )
                    for name, kind in columns.items()
                ),
                dataset,
            )
            for dataset, columns in datasets.items()
        }

    # -- relations ------------------------------------------------------------

    def query(
        self,
        node: exp.Expression,
        ctes: Mapping[str, Relation],
        outer: _Scope | None = None,
    ) -> Relation:
        if id(node) not in self.answers:
            self.answers[id(node)] = self._query(node, ctes, outer)
        return self.answers[id(node)]

    def _query(self, node, ctes, outer) -> Relation:
        ctes = dict(ctes)
        with_ = node.args.get("with_")
        for cte in with_.expressions if with_ is not None else ():
            ctes[cte.alias] = self._renamed(self.query(cte.this, ctes), cte)
        if isinstance(node, exp.Subquery):
            return self.query(node.this, ctes, outer)
        if isinstance(node, exp.SetOperation):
            left = self.query(node.this, ctes, outer)
            right = self.query(node.expression, ctes, outer)
            result = self._union(left, right)
            scope = _Scope({"": result}, {}, outer)
            for key in ("order", "limit", "offset"):
                if (modifier := node.args.get(key)) is not None:
                    self._check(modifier, scope, ctes)
            return result
        return self._select(node, ctes, outer)

    @staticmethod
    def _union(left: Relation, right: Relation) -> Relation:
        if len(left.columns) != len(right.columns):
            return Relation(tuple((name, None) for name, _ in left.columns))
        return Relation(
            tuple(
                (name, _together(kind, other) if kind and other else None)
                for (name, kind), (_, other) in zip(
                    left.columns, right.columns, strict=True
                )
            )
        )

    @staticmethod
    def _renamed(relation: Relation, holder: exp.Expression) -> Relation:
        """``q(x, y)`` names the columns of a subquery or a CTE anew."""
        alias = holder.args.get("alias")
        names = alias.args.get("columns") if isinstance(alias, exp.TableAlias) else None
        if not names:
            return relation
        given = [name.name for name in names]
        rest = relation.columns[len(given) :]
        kinds = [kind for _, kind in relation.columns[: len(given)]]
        return Relation((*zip(given, kinds, strict=False), *rest))

    def _source(self, node: exp.Expression, ctes) -> tuple[str, Relation]:
        if isinstance(node, exp.Table):
            relation = ctes.get(node.name)
            if relation is None and node.name in self.datasets:
                relation = replace(self.datasets[node.name], table=node)
        else:
            relation = self.query(node, ctes)
        # The caller has refused every unknown table with a message of its own.
        return node.alias_or_name, self._renamed(relation or Relation(()), node)

    def _select(self, select, ctes, outer) -> Relation:
        relations: dict[str, Relation] = {}
        joins = select.args.get("joins") or ()
        for part in (select.args.get("from_"), *joins):
            if part is not None:
                alias, relation = self._source(part.this, ctes)
                relations[alias or f" {len(relations)}"] = relation
        scope = _Scope(relations, {}, outer)
        for node in self._own_nodes(select):
            if isinstance(node, exp.Alias):
                scope.aliases.setdefault(node.alias.lower(), node.this)
        # The queries inside it first: whether one gives a time is asked below.
        for node in list(self._own_nodes(select)):
            for child in node.iter_expressions():
                if isinstance(child, exp.Query) and node.arg_key not in {
                    "from_",
                    "with_",
                    "joins",
                }:
                    self.query(child, ctes, scope)
        for key, value in select.args.items():
            if key == "joins":
                for join in joins:
                    for name in ("on", "using"):
                        self._check(join.args.get(name), scope, ctes)
            elif key not in {"from_", "with_"}:
                self._check(value, scope, ctes)
        columns: list[tuple[str, str | None]] = []
        for item in select.expressions:
            star = item.this if isinstance(item, exp.Column) else item
            if isinstance(star, exp.Star):
                shown = list(self._star(star, item, relations))
                columns += [column for _, column in shown]
                self._spell_out(star, item, shown, relations)
            else:
                columns.append((item.output_name, self._kind(item, scope)))
            # A star over a join of stars doubles them with every step.
            if len(columns) > MAX_COLUMNS:
                raise UnknownColumn("This query has too many columns; name the ones you need.")
        return Relation(tuple(columns))

    @staticmethod
    def _star(star, item, relations):
        left_out = {column.name.lower() for column in star.args.get("except_") or ()}
        wanted = item.table.lower() if isinstance(item, exp.Column) else ""
        for alias, relation in relations.items():
            if not wanted or alias.lower() == wanted:
                for column in relation.columns:
                    if column[0].lower() not in left_out:
                        yield alias, column

    def _spell_out(self, star, item, shown, relations) -> None:
        """Note what a star stands for, unless one of its columns has no name to
        call it by: an expression without an alias, or two of one name."""
        named = [(alias.lower(), name.lower()) for alias, (name, _) in shown]
        if (
            all(name for _, name in named)
            and len(set(named)) == len(named)
            and (len(relations) == 1 or not any(alias.startswith(" ") for alias in relations))
            and not any(value for key, value in star.args.items() if key != "except_")
        ):
            self.names.stars.append(
                (
                    item,
                    [
                        exp.column(name, table=alias if len(relations) > 1 else None)
                        for alias, (name, _) in shown
                    ],
                )
            )

    # -- names ------------------------------------------------------------------

    @staticmethod
    def _own_nodes(root: exp.Expression) -> Iterator[exp.Expression]:
        """Nodes of one SELECT, without those of the queries inside it."""
        stack = [root]
        while stack:
            node = stack.pop()
            yield node
            stack += [
                child
                for child in node.iter_expressions()
                if not isinstance(child, exp.Query)
            ]

    def _check(self, value, scope, ctes) -> None:
        for root in value if isinstance(value, list) else [value]:
            if not isinstance(root, exp.Expression):
                continue
            for node in self._own_nodes(root):
                if isinstance(node, exp.Column):
                    if not isinstance(node.this, exp.Star):
                        self._column(node, scope)
                    elif node.table:
                        self._relation(node.table, scope)
                elif isinstance(node, exp.Identifier) and node is root:
                    self._column(exp.column(node.copy()), scope)  # USING (id)
                elif self._makes_text(node):
                    kind = self._kind(self._argument(node), scope)
                    if kind in {NANOSECONDS, DAY}:
                        self.names.time_texts.append((node, kind))

    @staticmethod
    def _makes_text(node) -> bool:
        if isinstance(node, exp.Cast):
            return node.to.is_type(*exp.DataType.TEXT_TYPES)
        return isinstance(node, exp.Anonymous) and _function(node) == "tostring"

    @staticmethod
    def _argument(node):
        return node.this if isinstance(node, exp.Cast) else next(iter(node.expressions), None)

    @staticmethod
    def _relation(name: str, scope: _Scope) -> Relation:
        at: _Scope | None = scope
        while at is not None:
            for alias, relation in at.relations.items():
                if alias.lower() == name.lower():
                    return relation
            at = at.outer
        raise UnknownColumn(f"Unknown table or alias: {name}.")

    def _attribute(self, column: exp.Column, relation: Relation) -> None:
        bracket, name = column.parent, column.name.lower()
        if (
            relation.table is not None
            and name in ATTRIBUTE_MAPS
            and isinstance(bracket, exp.Bracket)
            and column.arg_key == "this"
            and len(bracket.expressions) == 1
            and isinstance(key := bracket.expressions[0], exp.Literal)
            and key.is_string
        ):
            found = Attribute(bracket, name, key.this, relation.table)
            if all(found.node is not other.node for other in self.names.attributes):
                self.names.attributes.append(found)

    def _column(self, node: exp.Column, scope: _Scope) -> str | None:
        """The kind of a column. Raises ``UnknownColumn`` if there is none."""
        name = node.name
        at: _Scope | None = scope
        relations = [self._relation(node.table, scope)] if node.table else None
        while at is not None:
            for relation in relations or at.relations.values():
                found, kind = relation.find(name)
                if found:
                    if (relation.dataset, name.lower()) in UPPER_CASE_COLUMNS:
                        self.names.upper_case.append(node)
                    self._attribute(node, relation)
                    return kind
            if relations:
                break
            if (aliased := at.aliases.get(name.lower())) is not None:
                if name.lower() not in at.kinds:
                    at.kinds[name.lower()] = None
                    at.kinds[name.lower()] = self._kind(aliased, at)
                return at.kinds[name.lower()]
            at = at.outer
        written = f"{node.table}.{name}" if node.table else name
        known = [
            column
            for relation in relations or scope.relations.values()
            for column, _ in relation.columns
        ]
        near = difflib.get_close_matches(name.lower(), known, n=1)
        hint = f" Did you mean {near[0]}?" if near else " See the catalog for the columns."
        raise UnknownColumn(f"Unknown column: {written}.{hint}")

    # -- times --------------------------------------------------------------------

    def _kind(self, node, scope) -> str | None:
        """Whether an expression is a time, and how TrajectDB holds it."""
        if node is None:
            return None
        if isinstance(node, exp.Column):
            return None if isinstance(node.this, exp.Star) else self._column(node, scope)
        if isinstance(node, exp.Subquery):
            answer = self.answers.get(id(node))
            return answer.columns[0][1] if answer and answer.columns else None
        if isinstance(node, _FIRST_NODES):
            return self._kind(node.this, scope)
        if isinstance(node, exp.Cast):
            to = node.to.sql().upper()
            return NANOSECONDS if "DATETIME" in to else DAY if "DATE" in to else None
        if isinstance(node, exp.Array):
            kinds = {self._kind(item, scope) for item in node.expressions}
            return LIST if kinds and kinds <= {NANOSECONDS, CLOCK} else None
        if isinstance(node, exp.TimestampTrunc | exp.DateTrunc):
            return NANOSECONDS
        if isinstance(node, exp.DateAdd):
            return self._moved(self._kind(node.this, scope), node)
        if isinstance(node, exp.Add | exp.Sub):
            for side, by in ((node.this, node.expression), (node.expression, node.this)):
                if isinstance(by, exp.Interval):
                    return self._moved(self._kind(side, scope), by)
            return None
        if isinstance(node, exp.Case | exp.If):
            branches = [node.args.get("true"), node.args.get("false"), node.args.get("default")]
            branches += [case.args.get("true") for case in node.args.get("ifs") or ()]
            return _together(*(self._kind(branch, scope) for branch in branches))
        if isinstance(node, exp.Greatest | exp.Least | exp.Coalesce):
            return _together(
                *(self._kind(value, scope) for value in (node.this, *node.expressions))
            )
        if isinstance(
            node, exp.Anonymous | exp.AnonymousAggFunc | exp.ParameterizedAgg
        ):
            return self._function_kind(node, scope)
        return None

    @staticmethod
    def _moved(kind: str | None, by: exp.Expression) -> str | None:
        """A day moved by hours is a time; moved by days it is a day."""
        unit = by.args.get("unit")
        whole = unit is not None and unit.name.upper() in {"DAY", "WEEK", "MONTH", "QUARTER", "YEAR"}
        return NANOSECONDS if kind == DAY and not whole else kind

    def _function_kind(self, node, scope) -> str | None:
        name = _function(node)
        # A parametric aggregate keeps its parameters in ``expressions``.
        arguments = (
            node.args.get("params") or []
            if isinstance(node, exp.ParameterizedAgg)
            else node.expressions
        )
        if name in _TO_TIME:
            return NANOSECONDS
        if name == "todate":
            return DAY
        if not arguments:
            return None
        if name in {"grouparray", "groupuniqarray", "topk"}:
            inner = self._kind(arguments[0], scope)
            return LIST if inner in {NANOSECONDS, CLOCK} else None
        if name in _FIRST:
            return self._kind(arguments[0], scope)
        if name in _ANY_ARGUMENT:
            return _together(*(self._kind(value, scope) for value in arguments))
        if name == "if":
            return _together(*(self._kind(value, scope) for value in arguments[1:]))
        if name == "multiif":
            values = [*arguments[1::2], arguments[-1]]
            return _together(*(self._kind(value, scope) for value in values))
        if name == "dateadd":
            return _together(*(self._kind(value, scope) for value in arguments))
        return None


def resolve(tree: exp.Expression, datasets: Mapping[str, Mapping[str, str]]) -> Names:
    """Raises ``UnknownColumn`` for a name that is no column in its place."""
    resolver = _Resolver(datasets)
    resolver.names.outputs = resolver.query(tree, {}).columns
    return resolver.names
