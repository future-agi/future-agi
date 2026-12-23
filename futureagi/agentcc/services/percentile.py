"""Percentiles calculated by PostgreSQL over every row of a queryset."""

from django.db.models import Aggregate, FloatField


class OrderedPercentile(Aggregate):
    """PostgreSQL ordered-set percentile aggregate (percentile_cont / percentile_disc)."""

    template = "%(function)s(%(fraction)s) WITHIN GROUP (ORDER BY %(expressions)s)"
    output_field = FloatField()
    window_compatible = False

    def __init__(self, function_name: str, fraction: float, expression, **extra):
        self.function = function_name
        super().__init__(
            expression,
            fraction=float(fraction),
            **extra,
        )
