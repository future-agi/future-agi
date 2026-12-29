"""Public, API-key Observe query surface (runs, traces and threads).

The package turns the LangSmith-style ``filter=`` expression, ``select=``,
``order=`` and cursor parameters of ``/tracer/public/v1/`` into the canonical
Observe filter DSL and a bounded, project-scoped ClickHouse read.
"""

from tracer.services.public_query.expression import (
    Comparison,
    PublicQueryError,
    parse_filter_expression,
)

__all__ = ["Comparison", "PublicQueryError", "parse_filter_expression"]
