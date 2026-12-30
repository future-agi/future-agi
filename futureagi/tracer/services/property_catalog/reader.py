"""The application's own properties together with the observed span attributes.

``fi_observed_attribute_keys`` and ``fi_observed_attribute_values`` hold a row
each time a key or value is seen, so a read groups them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from django.db import DatabaseError

from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.utils.property_registry import normalize_custom_attribute_source

from .codec import like_contains_pattern, validate_text
from .cursor import (
    PROPERTY_CATALOG_CURSOR_SALT,
    _validate_order,
    decode_current_cursor,
    encode_current_cursor,
    normalize_property_catalog_query,
    validate_page_size,
    validate_scope,
)
from .models import PropertyCategory, PropertyDefinition, PropertyKind, PropertyRole
from .runtime_limits import RUNTIME_LIMITS
from .source_adapters import (
    _METRIC_CONTEXT_LEVELS,
    CurrentDefinitionSource,
    _span_attribute_aggregations,
    definition_metric,
    definition_order,
    resolve_span_attribute_type,
    source_allowed,
    source_matches,
)

PROPERTY_CATALOG_MAX_SEARCH_BYTES = RUNTIME_LIMITS.max_search_bytes
PROPERTY_CATALOG_QUERY_WALL_MS = RUNTIME_LIMITS.query_wall_ms
logger = logging.getLogger(__name__)


class PropertyCatalogUnavailable(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("The property catalog is temporarily unavailable.")


@dataclass(frozen=True, slots=True)
class PropertyCatalogPage:
    metrics: tuple[dict[str, Any], ...]
    has_more: bool
    next_cursor: str | None
    total: None = None
    total_is_exact: bool = False
    category_counts: dict[str, int] | None = None
    category_counts_exact: bool = False


_TABLES = {
    "observed_attribute_keys": "fi_observed_attribute_keys",
    "observed_attribute_values": "fi_observed_attribute_values",
}


def observed_table(database: str | None, table: str) -> str:
    """The table's name in TrajectDB. It has one database, so ``database``, the
    setting of the ClickHouse catalog that callers still pass, says nothing."""
    try:
        return _TABLES[table]
    except KeyError:
        raise ValueError("invalid observed catalog table") from None


class ObservedRead:
    """The statements of one request, all under one deadline. ``executor`` is a
    ``TrajectDbQueryService``."""

    def __init__(self, executor=None, *, catalog_database=None, deadline=None):
        self.database = catalog_database
        self.deadline = deadline or ReadDeadline.start(PROPERTY_CATALOG_QUERY_WALL_MS)
        self.executor = executor or TrajectDbQueryService()
        self.query_count = 0

    def execute(self, sql, params, limit):
        """At most ``limit`` rows; more, or a failed read, is
        ``PropertyCatalogUnavailable``."""
        try:
            rows = self.executor.execute(
                sql,
                params,
                timeout_ms=self.deadline.remaining_ms(floor_ms=1),
                max_response_bytes=RUNTIME_LIMITS.read_max_result_bytes,
            ).as_dicts()
            self.query_count += 1
            self.deadline.remaining_ms(floor_ms=1)
        except Exception as exc:
            raise PropertyCatalogUnavailable("query_failed") from exc
        if len(rows) > limit:
            raise PropertyCatalogUnavailable("query_failed")
        return rows

    @staticmethod
    def scope_params(scope):
        return {
            "organization_id": str(scope["organization_id"]),
            "workspace_id": str(scope["workspace_id"]),
            "project_ids": [str(project) for project in scope["project_ids"]],
        }


# The rows of the tables a request may see.
SCOPE_SQL = (
    "organization_id = {organization_id:String} "
    "AND workspace_id = {workspace_id:String} "
    "AND project_id IN {project_ids:Array(String)}"
)
_KEYS_SQL = (
    f"FROM {_TABLES['observed_attribute_keys']} WHERE {SCOPE_SQL} "
    "AND source_kind = 'custom_attribute' AND attribute_key != '' "
    "AND key_folded LIKE {search:String}"
)
# A key is a metric when every span that has it holds a number there.
_ROLE_SQL = {
    "": "",
    "metric": "HAVING countIf(attribute_type != 'number') = 0 ",
    "dimension": "HAVING countIf(attribute_type != 'number') > 0 ",
}


class PropertyCatalogReader:
    def __init__(
        self,
        executor=None,
        *,
        catalog_database=None,
        definition_source=None,
        deadline=None,
    ):
        self.observed = ObservedRead(
            executor, catalog_database=catalog_database, deadline=deadline
        )
        self.definitions = definition_source or CurrentDefinitionSource(
            self.observed.deadline
        )

    def read_page(
        self,
        *,
        scope: dict[str, Any],
        query: dict[str, Any],
        page_size: int,
        cursor_token: str | None = None,
        include_counts: bool = False,
    ) -> PropertyCatalogPage:
        scope = self._validate_scope(scope)
        query = self._validate_query(query)
        validate_page_size(page_size)
        # Use the shared signed-keyset primitives with the complete normalized
        # query. The older inventory normalizer intentionally knows nothing of
        # metric context/level; dropping either would permit cross-grain replay.
        after = (
            _validate_order(
                decode_current_cursor(
                    token=cursor_token,
                    salt=PROPERTY_CATALOG_CURSOR_SALT,
                    scope=scope,
                    query=query,
                    page_size=page_size,
                )
            )
            if cursor_token
            else None
        )
        try:
            definitions = list(
                self.definitions.read_page(
                    scope=scope, query=query, after=after, limit=page_size + 1
                )
            )
            definitions.extend(self._observed_keys(scope, query, after, page_size + 1))
            self.observed.deadline.remaining_ms(floor_ms=1)
        except PropertyCatalogUnavailable:
            raise
        except Exception as exc:
            raise PropertyCatalogUnavailable("definition_read_failed") from exc
        definitions.sort(key=definition_order)
        visible = definitions[:page_size]
        has_more = len(definitions) > page_size
        next_cursor = (
            encode_current_cursor(
                salt=PROPERTY_CATALOG_CURSOR_SALT,
                scope=scope,
                query=query,
                page_size=page_size,
                order=_validate_order(definition_order(visible[-1])),
            )
            if has_more
            else None
        )
        counts = None
        if include_counts and cursor_token is None:
            try:
                counts = self._category_counts(scope, query)
            except (PropertyCatalogUnavailable, DatabaseError, ReadDeadlineExceeded):
                # An unavailable total must not hide successfully loaded suggestions.
                logger.warning("property_catalog_counts_unavailable", exc_info=True)
        return PropertyCatalogPage(
            tuple(definition_metric(d) for d in visible),
            has_more,
            next_cursor,
            category_counts=counts,
            category_counts_exact=counts is not None,
        )

    @staticmethod
    def _includes_observed_keys(scope, query):
        return (
            bool(scope["project_ids"])
            and not query.get("level")
            and query.get("category") in {"", "custom_attribute"}
            and query.get("property_kind") in {"", "custom_attribute"}
            and source_matches(query.get("source", ""), "traces", ())
            and source_allowed(query.get("sources", ()), "traces")
        )

    def _category_counts(self, scope, query):
        # Category navigation changes the page, not the search-wide sidebar totals.
        query = {**query, "category": ""}
        counts = self.definitions.category_counts(scope=scope, query=query)
        if self._includes_observed_keys(scope, query):
            rows = self.observed.execute(
                "SELECT count() AS total FROM ("  # noqa: S608 - fixed SQL
                f"SELECT attribute_key {_KEYS_SQL} GROUP BY attribute_key "
                f"{_ROLE_SQL[query.get('role', '')]})",
                {
                    **ObservedRead.scope_params(scope),
                    "search": like_contains_pattern(query["search"]),
                },
                1,
            )
            if (
                len(rows) != 1
                or type(rows[0].get("total")) is not int
                or rows[0]["total"] < 0
            ):
                raise PropertyCatalogUnavailable("invalid_observed_count")
            counts[PropertyCategory.CUSTOM_ATTRIBUTE] = rows[0]["total"]
        counts["all"] = sum(counts.values())
        self.observed.deadline.remaining_ms(floor_ms=1)
        return counts

    def _observed_keys(self, scope, query, after, limit):
        if not self._includes_observed_keys(scope, query) or (
            after is not None and after[:3] > (3, 0, "traces")
        ):
            return ()
        key_after = (
            after[3:5]
            if after is not None and after[:3] == (3, 0, "traces")
            else ("", "")
        )
        sql = (
            "SELECT attribute_key, min(key_folded) AS folded, "  # noqa: S608
            f"groupUniqArray(attribute_type) AS attribute_types {_KEYS_SQL} "
            "AND (key_folded > {after_folded:String} "
            "OR (key_folded = {after_folded:String} "
            "AND attribute_key > {after_key:String})) "
            f"GROUP BY attribute_key {_ROLE_SQL[query.get('role', '')]}"
            "ORDER BY folded, attribute_key LIMIT {limit:UInt32}"
        )
        params = {
            **ObservedRead.scope_params(scope),
            "search": like_contains_pattern(query["search"]),
            "after_folded": key_after[0],
            "after_key": key_after[1],
            "limit": limit,
        }
        definitions = []
        for row in self.observed.execute(sql, params, limit):
            key = row["attribute_key"]
            if (
                not isinstance(key, str)
                or not key
                or row["folded"] != key.casefold()
            ):
                raise PropertyCatalogUnavailable("invalid_observed_key")
            types = tuple(sorted(set(row["attribute_types"])))
            if not types or not set(types) <= {
                "string",
                "number",
                "boolean",
                "array",
                "map",
                "json",
            }:
                raise PropertyCatalogUnavailable("invalid_observed_types")
            value_type = resolve_span_attribute_type(types)
            definitions.append(
                PropertyDefinition(
                    property_kind=PropertyKind.CUSTOM_ATTRIBUTE,
                    source_key=key,
                    category=PropertyCategory.CUSTOM_ATTRIBUTE,
                    category_rank=3,
                    source_rank=0,
                    definition_source="observed_attribute_keys",
                    primary_source="traces",
                    source_tokens=("attribute", "span", "traces", *types),
                    value_adapter="span_attribute_value",
                    name=key,
                    display_name=key,
                    value_type=value_type,
                    output_type=value_type,
                    role=(
                        PropertyRole.METRIC
                        if value_type == "number"
                        else PropertyRole.DIMENSION
                    ),
                    details={
                        "data_type": value_type,
                        "attribute_types": list(types),
                        "attribute_types_exact": False,
                        "allowed_aggregations": list(
                            _span_attribute_aggregations(types)
                        ),
                    },
                )
            )
        return tuple(definitions)

    _validate_scope = staticmethod(validate_scope)

    @staticmethod
    def _validate_query(query):
        normalized = normalize_property_catalog_query(query)
        for field, allowed in (
            ("context", _METRIC_CONTEXT_LEVELS),
            ("level", {"conversation", "span", "trace", "user"}),
        ):
            value = str(query.get(field) or "").strip()
            if value:
                if value not in allowed:
                    raise ValueError(f"invalid metric field {field}")
                normalized[field] = value
        if normalized["source"] and (
            normalized["category"] == "custom_attribute"
            or normalized["property_kind"] == "custom_attribute"
        ):
            normalized["source"] = normalize_custom_attribute_source(
                normalized["source"]
            )
        if len(normalized["search"].encode()) > PROPERTY_CATALOG_MAX_SEARCH_BYTES:
            raise ValueError("search exceeds the property catalog limit")
        validate_text(
            normalized["search"],
            field="search",
            max_bytes=PROPERTY_CATALOG_MAX_SEARCH_BYTES,
            allow_empty=True,
        )
        if normalized.get("role", "") not in {"", "metric", "dimension"}:
            raise ValueError("invalid property role")
        return normalized
