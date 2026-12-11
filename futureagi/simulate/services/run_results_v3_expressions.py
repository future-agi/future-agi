"""PostgreSQL expressions shared by simulation result read models."""

from django.db.models import (
    BooleanField,
    Case,
    Expression,
    F,
    FloatField,
    Func,
    QuerySet,
    TextField,
    Value,
    When,
)
from django.db.models.aggregates import Aggregate
from django.db.models.expressions import Col
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Greatest, Least, NullIf
from django.db.models.lookups import GreaterThan, Regex
from django.db.models.sql.datastructures import BaseTable

NUMERIC_JSON_PATTERN = r"^-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
# A score's text after ``lower(btrim(...))``, which may carry a plus sign.
NUMERIC_TEXT_PATTERN = r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$"
# The space a choice label may be padded with, as a regex bracket expression. It is
# named because ``[[:space:]]`` follows the database locale: this is that class under
# en_US.UTF8 (PG 16), where U+180E varies by glibc version.
LABEL_SPACE_CLASS = (
    "[ \t\n\r\f\v\u1680\u180e\u2000-\u2006\u2008-\u200a\u2028\u2029\u205f\u3000]"
)


class _LateralProjection(BaseTable):
    """Keep one scalar annotation from being expanded at every ORM reference."""

    def __init__(self, alias: str | None, parent_alias: str, expression: Expression):
        super().__init__("simulation_call_verdict", alias)
        self.parent_alias = parent_alias
        self.expression = expression

    def as_sql(self, compiler, connection):
        sql, params = compiler.compile(self.expression)
        alias = connection.ops.quote_name(self.table_alias)
        # OFFSET 0 prevents PostgreSQL from inlining the expensive expression.
        return f"CROSS JOIN LATERAL (SELECT {sql} AS value OFFSET 0) {alias}", params

    def relabeled_clone(self, change_map):
        return self.__class__(
            change_map.get(self.table_alias, self.table_alias),
            change_map.get(self.parent_alias, self.parent_alias),
            self.expression.relabeled_clone(change_map),
        )


def project_annotation(queryset: QuerySet, name: str) -> QuerySet:
    """Project an existing annotation once per call, retaining an ORM queryset."""
    queryset = queryset.all()
    query = queryset.query
    expression = query.annotations[name]
    alias = query.join(_LateralProjection(None, query.get_initial_alias(), expression))
    field = expression.output_field.clone()
    field.set_attributes_from_name("value")
    field.model = None
    query.annotations[name] = Col(alias, field)
    return queryset


class NormalizedEvalNumber(Func):
    """Keep numeric conversion compact during ORM expression traversal."""

    output_field = FloatField()

    def __init__(self, expression, *, pass_fail: bool):
        super().__init__(expression)
        self.pass_fail = pass_fail

    def as_sql(self, compiler, connection, **extra_context):
        normalized = self.source_expressions[0]
        numeric = Cast(normalized, FloatField())
        if self.pass_fail:
            converted = Case(
                When(GreaterThan(numeric, Value(0.0)), then=Value(1.0)),
                default=Value(0.0),
                output_field=FloatField(),
            )
        else:
            converted = Least(
                Greatest(
                    Case(
                        When(
                            GreaterThan(numeric, Value(1.0)),
                            then=numeric / Value(100.0),
                        ),
                        default=numeric,
                        output_field=FloatField(),
                    ),
                    Value(0.0),
                ),
                Value(1.0),
            )
        expression = Case(
            When(
                Regex(normalized, Value(NUMERIC_TEXT_PATTERN)),
                then=converted,
            ),
            output_field=FloatField(),
        )
        return compiler.compile(expression)


class PercentileCont(Aggregate):
    function = "PERCENTILE_CONT"
    name = "PercentileCont"
    output_field = FloatField()
    template = "%(function)s(%(percentile)s) WITHIN GROUP (ORDER BY %(expressions)s)"

    def __init__(self, expression, percentile: float, **extra):
        super().__init__(expression, percentile=percentile, **extra)


def _json_text(field: str | Expression, *keys: str):
    expression = F(field) if isinstance(field, str) else field
    for key in keys:
        expression = KeyTextTransform(key, expression)
    return NullIf(expression, Value(""), output_field=TextField())


def _safe_json_float(field: str, *keys: str):
    lookup = "__".join((field, *keys, "regex"))
    return Case(
        When(
            **{
                lookup: NUMERIC_JSON_PATTERN,
                "then": Cast(_json_text(field, *keys), FloatField()),
            }
        ),
        default=None,
        output_field=FloatField(),
    )


def score_text_in_range(text: str) -> bool:
    """``NormalizedEvalNumber``'s guard, for text matching NUMERIC_TEXT_PATTERN."""
    if len(text) > MAX_SCORE_TEXT_LENGTH:
        return False
    if not re.fullmatch(RANGE_CHECKED_TEXT_PATTERN, text):
        return False
    magnitude = Decimal(text).copy_abs()
    low, high = SCORE_MAGNITUDE_RANGE
    return not magnitude or low <= magnitude <= high


class _ScoreTextInRange(Func):
    """``score_text_in_range`` for text matching RANGE_CHECKED_TEXT_PATTERN."""

    output_field = BooleanField()

    def as_sql(
        self,
        compiler,
        connection,
        function=None,
        template=None,
        arg_joiner=None,
        **extra_context,
    ):
        text, params = compiler.compile(self.source_expressions[0])
        low, high = SCORE_MAGNITUDE_RANGE
        # CASE, so the numeric cast never sees text over the length bound.
        sql = (
            f"CASE WHEN length({text}) <= {MAX_SCORE_TEXT_LENGTH} THEN "
            f"coalesce(nullif(abs(({text})::numeric), 0), 1) BETWEEN {low} AND {high}"
            " END"
        )
        return sql, [*params, *params]


class _LateralProjection(BaseTable):
    """Keep one scalar annotation from being expanded at every ORM reference."""

    def __init__(self, alias: str | None, parent_alias: str, expression: Expression):
        super().__init__("simulation_call_verdict", alias)
        self.parent_alias = parent_alias
        self.expression = expression

    def as_sql(self, compiler, connection):
        sql, params = compiler.compile(self.expression)
        alias = connection.ops.quote_name(self.table_alias)
        # OFFSET 0 prevents PostgreSQL from inlining the expensive expression.
        return f"CROSS JOIN LATERAL (SELECT {sql} AS value OFFSET 0) {alias}", params

    def relabeled_clone(self, change_map):
        return self.__class__(
            change_map.get(self.table_alias, self.table_alias),
            change_map.get(self.parent_alias, self.parent_alias),
            self.expression.relabeled_clone(change_map),
        )

