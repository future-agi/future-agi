"""Tenant-scoped unit aggregation and bounded streaming, not Python populations."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, cast

from tracer.services.eval_tasks.sampling.overflow import SpanAttribute, SpanAttributes
from tracer.services.eval_tasks.sampling.policy import (
    ATTRIBUTE_SEMANTICS,
    HASH_SPACE,
    OVERFLOW_V1,
    RATE_DENOMINATOR,
    parse_time,
    prn_start_offset,
    rate_units,
    selection_seed,
    threshold,
)

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask

BATCH_SIZE = 1000
READ_SETTINGS = {
    "max_execution_time": 30,
    "max_query_size": 2097152,
    "optimize_move_to_prewhere": 0,
    "query_plan_merge_expressions": 0,
    "timeout_overflow_mode": "throw",
    "max_threads": 2,
    "max_result_bytes": 134217728,
    "max_bytes_to_read": 8589934592,
    "max_memory_usage": 536870912,
    "max_rows_to_read": 20_000_000,
    "read_overflow_mode": "throw",
    "max_bytes_before_external_group_by": 134217728,
    "max_bytes_before_external_sort": 134217728,
    "max_result_rows": 2_000_000,
    "result_overflow_mode": "throw",
}


class SamplingParams(dict):
    """Bound statement parameters plus the statement's own read contract.

    ``policy`` lets typed errors name the policy's attribute keys, ``proof``
    marks a live first-admission proof and ``read_settings`` may only tighten
    the sampling read budget.
    """

    policy: dict | None = None
    proof: bool = False
    read_settings: dict | None = None


class SamplingQuery:
    def __init__(
        self,
        task: EvalTask,
        policy: dict,
        version: str,
        snapshot: datetime,
        *,
        scan_window: dict | None = None,
    ) -> None:
        self.task, self.policy, self.version = task, policy, version
        self.scan_window = scan_window or (
            policy["window"]
            if policy["mode"] == "closed"
            else {
                "start": max(
                    parse_time(policy["window"]["start"]), snapshot - timedelta(days=1)
                ).isoformat(),
                "end": snapshot.isoformat(),
            }
        )
        self.params = SamplingParams(
            sp_project=str(task.project_id),
            sp_version=version,
            # Independent policies hash with their own version; coordinated
            # policies share one permanent seed per project and panel.
            sp_seed=selection_seed(
                policy, version=version, project_id=str(task.project_id)
            ),
            sp_start=parse_time(self.scan_window["start"]),
            sp_end=parse_time(self.scan_window["end"]),
            sp_snapshot=snapshot,
        )
        self.params.policy = policy
        self._counter = 0
        self._span_attrs = self._new_span_attributes()
        self.live_floor: datetime | None = None
        self.proof_row_ids: tuple[str, ...] | None = None
        self.proof_unit_ids: list[str] | None = None
        self.member_unit_ids: list[str] | None = None
        self.current_state = False

    def bind(self, value: object) -> str:
        self._counter += 1
        key = f"sp_value_{self._counter}"
        self.params[key] = value
        return f"%({key})s"

    def _new_span_attributes(self) -> SpanAttributes | None:
        if self.policy.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1:
            return SpanAttributes(self.policy, self.bind)
        return None

    def _slot(self, item: dict) -> SpanAttribute | None:
        if self._span_attrs is not None and item.get("source", "span") == "span":
            return self._span_attrs.slots.get(item["key"])
        return None

    def attribute(self, item: dict) -> tuple[str, str]:
        if item.get("source", "span") == "span":
            from tracer.services.clickhouse.v2.trajectory_sql import (
                refuse_promoted_attribute_sql,
            )

            # A promoted content key left attributes_extra on items_v1 rows
            # and the sentinels are not span data: no exact SQL while the
            # trajectory store is readable. This runs before the overflow
            # resolve below, which also reads attributes_extra, so neither
            # attribute semantics can answer a promoted key from the JSON.
            task = getattr(self, "task", None)
            refuse_promoted_attribute_sql(
                item["key"],
                surface="eval_task_sampling",
                project_ids=getattr(task, "project_id", None),
            )
        if self._span_attrs is not None and item.get("source", "span") == "span":
            return self._span_attrs.resolve(item["key"])
        if item.get("source", "span") == "span":
            key = self.bind(item["key"])
            exists = f"(mapContains(s.attrs_string, {key}) OR mapContains(s.attrs_number, {key}) OR mapContains(s.attrs_bool, {key}) OR JSONHas(toJSONString(s.attributes_extra), {key}))"
            value = f"multiIf(mapContains(s.attrs_string, {key}), s.attrs_string[{key}], mapContains(s.attrs_number, {key}), toString(s.attrs_number[{key}]), mapContains(s.attrs_bool, {key}), if(s.attrs_bool[{key}], 'true', 'false'), JSON_VALUE(toJSONString(s.attributes_extra), {self._json_path(item['key'])}))"
        else:
            column = "resource_attrs" if item["source"] == "resource" else "metadata"
            # ClickHouse typed JSON columns split dotted keys (e.g.
            # "service.name") into nested objects when serialized by
            # toJSONString(), so traverse each dot-separated segment.
            parts = item["key"].split(".")
            key_args = ", ".join(self.bind(part) for part in parts)
            exists = f"JSONHas(toJSONString(s.{column}), {key_args})"
            value = (
                f"JSON_VALUE(toJSONString(s.{column}), {self._json_path_parts(parts)})"
            )
        return exists, value

    def _json_path(self, key: str) -> str:
        import json

        return self.bind("$." + json.dumps(key))

    def _json_path_parts(self, parts: list[str]) -> str:
        import json

        return self.bind("$." + ".".join(json.dumps(part) for part in parts))

    def predicate(self, item: dict) -> str:
        exists, value = self.attribute(item)
        op = item["op"]
        if op in ("exists", "missing"):
            return exists if op == "exists" else f"NOT {exists}"
        if op in ("gt", "gte", "lt", "lte"):
            symbol = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
            return f"({exists} AND toFloat64OrNull({value}) {symbol} {self.bind(item['values'][0])})"
        # Strings and booleans compare as text. A JSON number keeps its text
        # form (an attribute stored as the string "42.0" still matches) and
        # also compares as a number: 42 and 42.0 are one value, while
        # ClickHouse renders a stored Float64 42 as '42' and Python renders
        # 42.0 as '42.0'. Both sides must be exact for the numeric branch: the
        # predicate value must be one Float64 holds exactly, and the stored
        # text must round-trip through Float64 (toString renders the shortest
        # round-trip form, so every stored number does). A 17-digit id stored
        # as text, such as "9007199254740993", never matches its rounded
        # neighbour 9007199254740992 in either direction.
        texts, numbers = [], []
        for v in item["values"]:
            if isinstance(v, bool):
                texts.append(str(v).lower())
            elif isinstance(v, str):
                texts.append(v)
            else:
                texts.append(str(v))
                try:
                    if float(v) == v:
                        numbers.append(float(v))
                except OverflowError:
                    pass  # Beyond Float64: only its digits can match.
        matches = []
        if texts:
            matches.append(f"{value} IN {self.bind(tuple(texts))}")
        if numbers:
            # A non-numeric value parses to NULL: no number matches it.
            parsed = f"toFloat64OrNull({value})"
            matches.append(
                f"ifNull({parsed} IN {self.bind(tuple(numbers))} "
                f"AND toString({parsed}) = {value}, 0)"
            )
        matched = " OR ".join(matches)
        if slot := self._slot(item):
            scalar_match = f"{slot.scalar} AND ({matched})"
            return (
                f"({exists} AND {scalar_match})"
                if op == "in"
                else f"({exists} AND NOT ({scalar_match}))"
            )
        return (
            f"({exists} AND ({matched}))"
            if op == "in"
            else f"({exists} AND NOT ({matched}))"
        )

    def _rule_case(self, values: list[str]) -> str:
        args = []
        for index, value in enumerate(values[:-1]):
            args.extend([f"rule_index = {index}", value])
        return f"multiIf({', '.join([*args, values[-1]])})" if args else values[-1]

    def _live_selected(self, rules: list[dict]) -> str:
        """Bernoulli selection per rule on fixed-width uppercase hash text.

        Without a start point a unit is selected when its hash is below the
        rate threshold (the historical statement, parameter for parameter).
        With a start point S and width T it is selected when
        ``(hash - S) mod 2**256 < T``: the interval [S, S + T) on the circle,
        split in two when it wraps past the top.
        """

        start = self.policy.get("prn_start", 0)
        if not start:
            thresholds = self._rule_case(
                [self.bind(threshold(rule.get("rate", 100))) for rule in rules]
            )
            return f"concat('0', unit_hash) < {thresholds}"
        key = "concat('0', unit_hash)"
        offset = prn_start_offset(start)
        begin = self.bind(f"{offset:065X}")
        cases = []
        for rule in rules:
            width = int(threshold(rule.get("rate", 100)), 16)
            end = offset + width
            if width >= HASH_SPACE:
                cases.append("1")
            elif end <= HASH_SPACE:
                cases.append(
                    f"({key} >= {begin} AND {key} < {self.bind(f'{end:065X}')})"
                )
            else:
                wrapped = self.bind(f"{end - HASH_SPACE:065X}")
                cases.append(f"({key} >= {begin} OR {key} < {wrapped})")
        return self._rule_case(cases)

    @staticmethod
    def _session_usage_filtered(filters: dict) -> bool:
        """Whether the row filters read session usage totals (as the list does)."""
        from tracer.selectors.eval_tasks.row_resolver import (
            _validated_task_filter_items,
            _validated_task_filters,
        )
        from tracer.services.clickhouse.query_builders.session_list import (
            SessionListQueryBuilder,
        )

        validated = _validated_task_filters(filters)
        return SessionListQueryBuilder.filters_need_session_usage(
            [
                *_validated_task_filter_items(validated, "filters"),
                *_validated_task_filter_items(validated, "span_attributes_filters"),
            ]
        )

    def _source(self) -> str:
        from tracer.selectors.eval_tasks.row_resolver import _build_sample_query
        from tracer.services.clickhouse.query_builders.base import _unix_microseconds
        from tracer.services.clickhouse.query_builders.session_list import (
            ResolvedSpanSource,
        )
        from tracer.services.clickhouse.v2.id_remap_sql import resolved_id_expr

        self._span_attrs = self._new_span_attributes()
        filters = deepcopy(self.task.filters or {})
        filters["filters"] = list(filters.get("filters") or [])
        filters["filters"].append(
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        self.scan_window["start"],
                        self.scan_window["end"],
                    ],
                },
            }
        )
        row_type = self.task.row_type
        # Pending proofs use current winners, but the same logical span key
        # and trace-local dependencies as closed admission.
        closed_spans = self.policy["mode"] == "closed" and row_type == "spans"
        eligible, params = _build_sample_query(
            project_id=str(self.task.project_id),
            row_type=row_type,
            salt=self.version,
            sampling_rate=100,
            filters=filters,
            limit=None,
            resolved_source=ResolvedSpanSource.SAMPLING,
            trace_scoped_span_ids=closed_spans,
        )
        self.params.update(params)
        session = "toString(s.trace_session_id)"
        user = "toString(s.end_user_id)"
        unit = self.policy["sampling_unit"]
        if unit == "attribute":
            exists, value = self.attribute(self.policy["unit_attribute"])
            slot = self._slot(self.policy["unit_attribute"])
            identity = slot.identity() if slot else f"if({exists}, {value}, '')"
        else:
            identity = {
                "span": "s.id",
                "trace": "s.trace_id",
                "session": session,
                "user": user,
            }[unit]
        row_id = {"spans": "s.id", "traces": "s.trace_id", "sessions": session}[
            row_type
        ]
        valid_id = f"({identity} IS NOT NULL AND {identity} NOT IN ('', '00000000-0000-0000-0000-000000000000'))"
        fallback_unit = {"spans": "span", "traces": "trace", "sessions": "session"}[
            row_type
        ]
        fallback = (
            "''"
            if self.policy["missing_id"] == "exclude"
            else f"concat('{fallback_unit}:', {row_id})"
        )
        unit_id = (
            f"if({valid_id}, concat('{unit}:', assumeNotNull({identity})), {fallback})"
        )
        rules = self.policy["strata"]
        conditions = []
        for index, rule in enumerate(rules):
            conditions.extend(
                [
                    " AND ".join(f"({self.predicate(p)})" for p in rule["filters"])
                    or "1",
                    str(index),
                ]
            )
        rule_expr = (
            f"multiIf({', '.join([*conditions, str(len(rules))])})"
            if conditions
            else "0"
        )
        groups = []
        for item in self.policy["group_by"]:
            exists, value = self.attribute(item)
            if slot := self._slot(item):
                groups.append(
                    f"if({exists} AND NOT {slot.scalar}, '[1,null]', "
                    f"toJSONString(tuple(toUInt8({exists}), toString({value}))))"
                )
            else:
                groups.append(f"toJSONString(tuple({exists}, {value}))")
        groups_expr = (
            "[" + ", ".join(groups) + "]" if groups else "CAST([], 'Array(String)')"
        )
        output_scope = "" if row_type == "spans" else "AND s.parent_span_id = ''"
        if closed_spans and self.proof_row_ids is not None:
            # Other spans can witness eligibility, but aren't pending rows in
            # this batch; don't evaluate their units or group bounds.
            output_scope = "AND s.id IN %(sp_current_ids)s"
        eligible_key = "(s.trace_id, s.id)" if closed_spans else row_id
        eligible_id = {
            "spans": "trace_id, id" if closed_spans else "id",
            "traces": "trace_id",
            "sessions": "session_id",
        }[row_type]
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )

        hour_scope = """toStartOfHour(start_time) >= toStartOfHour(toDateTime64(%(sp_start)s, 6, 'UTC'))
            AND toStartOfHour(start_time) <= toStartOfHour(toDateTime64(%(sp_end)s, 6, 'UTC') - INTERVAL 1 MICROSECOND)"""
        closed_snapshot = self.policy["mode"] == "closed" and not self.current_state
        if closed_snapshot or self.proof_unit_ids is not None:
            self.params["sp_snapshot_ns"] = (
                _unix_microseconds(self.params["sp_snapshot"]) * 1000
            )
        # The three inequalities are the half-open bound on source_arrival's
        # greatest(created_at, updated_at, version clock), on physical rows.
        cutoff = (
            " AND _version < %(sp_snapshot_ns)s AND created_at < %(sp_snapshot)s"
            " AND updated_at < %(sp_snapshot)s"
            if closed_snapshot
            else ""
        )
        seed_bounds = hour_scope + cutoff
        if closed_spans:
            # Only discovery uses event time. A correction or tombstone under
            # a different hour, and an earlier root, belong to the same trace.
            seed_bounds += " AND start_time >= %(sp_start)s AND start_time < %(sp_end)s"
        root_only = " WHERE parent_span_id = ''"
        if closed_spans or (
            row_type == "sessions" and self._session_usage_filtered(filters)
        ):
            # Any in-window span (not necessarily the root) can seed its trace.
            root_only = ""
        candidate_traces = f"trace_id IN (SELECT trace_id FROM spans PREWHERE project_id = %(sp_project)s AND {seed_bounds}{root_only})"
        scope = f"project_id = %(sp_project)s AND {hour_scope}"
        if row_type != "spans" or closed_spans:
            scope = f"project_id = %(sp_project)s AND {candidate_traces}"
        elif self.live_floor is not None:
            self.params["sp_arrival_floor_ns"] = (
                int(self.live_floor.timestamp() * 1_000_000) * 1000
            )
            # A version lower bound cannot discard the maximum version of an
            # identity that has a change in this delta. Never push an upper
            # bound, tombstone or mutable attribute below latest-state replay.
            scope += " AND _version >= %(sp_arrival_floor_ns)s"
        if self.proof_unit_ids is not None or self.member_unit_ids is not None:
            from tracer.services.eval_tasks.sampling.unit_scope import (
                physical_unit_scope,
            )

            attribute_value = None
            if unit == "attribute":
                exists, value = self.attribute(self.policy["unit_attribute"])
                slot = self._slot(self.policy["unit_attribute"])
                attribute_value = (
                    slot.identity(physical=True)
                    if slot
                    else f"if({exists}, {value}, '')".replace("s.", "")
                )
            if self.proof_unit_ids is not None:
                unit_scope, unit_params = physical_unit_scope(
                    unit_ids=self.proof_unit_ids,
                    sampling_unit=unit,
                    row_type=row_type,
                    attribute_value_sql=attribute_value,
                    bounds_sql=f"{hour_scope} AND _version < %(sp_snapshot_ns)s",
                )
                scope = (
                    unit_scope
                    if row_type == "spans"
                    else f"{unit_scope} AND {candidate_traces}"
                )
            else:
                assert self.member_unit_ids is not None
                # Closed expansion: read only this batch's frozen members, not
                # the whole window once per batch. Whole traces (or sessions
                # with their remap aliases) keep row filters identical to a
                # full-window read.
                unit_scope, unit_params = physical_unit_scope(
                    unit_ids=self.member_unit_ids,
                    sampling_unit=unit,
                    row_type=row_type,
                    attribute_value_sql=attribute_value,
                    bounds_sql=seed_bounds,
                    span_closure="trace",
                    param_prefix="sp_member",
                )
                # For span pages this already restricts the trace seed to the
                # window. Intersecting with the full seed would rescan it.
                scope = unit_scope if closed_spans else f"({scope}) AND ({unit_scope})"
            self.params.update(unit_params)
        if self.proof_row_ids is not None:
            self.params["sp_current_ids"] = self.proof_row_ids
            if closed_spans:
                scope = """project_id = %(sp_project)s AND trace_id IN (
                    SELECT trace_id FROM spans PREWHERE project_id = %(sp_project)s
                    WHERE id IN %(sp_current_ids)s)"""
            elif row_type == "spans":
                scope = "project_id = %(sp_project)s AND id IN %(sp_current_ids)s"
            elif row_type == "traces":
                scope = "project_id = %(sp_project)s AND trace_id IN %(sp_current_ids)s"
            else:
                from tracer.services.clickhouse.v2.id_remap_sql import (
                    bounded_survivor_map_subquery,
                )

                aliases = bounded_survivor_map_subquery(
                    "trace_session_id_remap", candidate_param="sp_current_ids"
                )
                scope = f"""project_id = %(sp_project)s AND trace_id IN (
                    SELECT trace_id FROM spans PREWHERE project_id = %(sp_project)s
                    WHERE trace_session_id IN %(sp_current_ids)s OR trace_session_id IN (
                        SELECT any_id FROM ({aliases}) WHERE survivor_id IN %(sp_current_ids)s
                    ))"""
        scope += cutoff
        latest_builder = SpanListQueryBuilderV2(project_id=str(self.task.project_id))
        # Remap groups are expanded only for ids touched by this scope. ClickHouse
        # inlines a CTE at every reference, so discovering those ids from ``raw``
        # replayed the latest state once more per map and per ``sampling_source``
        # reference. Every row ``raw`` replays is a physical row admitted by this
        # same scope, so the ids the scope admits are a superset of the replayed
        # ids and every remap group containing a replayed id is still expanded:
        # the joined survivor of every ``raw`` row is unchanged. The scope (and
        # its bound unit pages) appears once more in the statement, not per map.
        maps = [
            f"""sampling_touched AS (
                SELECT trace_session_id, end_user_id FROM {latest_builder.TABLE}
                PREWHERE {scope}
            )"""
        ]
        for kind, column, table in (
            ("session", "trace_session_id", "trace_session_id_remap"),
            ("user", "end_user_id", "end_user_id_remap"),
        ):
            touched = f"SELECT {column} FROM sampling_touched"
            maps.append(f"""{kind}_map AS (
                SELECT any_id, argMin(survivor_id, toString(survivor_id)) AS survivor_id FROM (
                    SELECT arrayJoin(arrayDistinct(arrayConcat(groupArray(old_id), [new_id]))) AS any_id,
                           argMin(old_id, toString(old_id)) AS survivor_id
                    FROM {table} FINAL WHERE new_id IN (
                        SELECT new_id FROM {table} FINAL
                        WHERE old_id IN ({touched}) OR new_id IN ({touched})
                    ) GROUP BY new_id
                ) GROUP BY any_id
            )""")
        arrival = "greatest(created_at, updated_at, fromUnixTimestamp64Nano(toInt64(_version), 'UTC'))"
        consumer = " ".join(
            [
                eligible,
                unit_id,
                rule_expr,
                groups_expr,
                arrival,
                "project_id trace_id id start_time parent_span_id trace_session_id end_user_id is_deleted",
            ]
        )
        with_clause = self._span_attrs.with_clause() if self._span_attrs else ""
        if with_clause:
            consumer += " " + with_clause
        latest = latest_builder._latest_state_source_sql(
            "sampling_latest",
            scope_sql=scope,
            consumer_sql=consumer,
            logical_span_key=closed_spans,
        )
        from tracer.services.eval_tasks.sampling.errors import (
            MAX_GROUP_VALUE_BYTES,
            MAX_UNIT_ID_BYTES,
            OVERSIZED_GROUP_MARKER,
            OVERSIZED_UNIT_MARKER,
        )

        # Oversized identities fail the read with a constant marker naming
        # which bound (and which group-by position) was exceeded. Values are
        # never truncated, hashed or silently dropped from the population.
        bounds_check = "".join(
            [
                f"\n              AND throwIf(length(p.unit_id) > {MAX_UNIT_ID_BYTES}, '{OVERSIZED_UNIT_MARKER}') = 0",
                *(
                    f"\n              AND throwIf(length(p.groups[{index + 1}]) > {MAX_GROUP_VALUE_BYTES}, '{OVERSIZED_GROUP_MARKER}{index}') = 0"
                    for index in range(len(self.policy["group_by"]))
                ),
            ]
        )
        canonical_session = resolved_id_expr("s.trace_session_id", "sm")
        canonical_user = resolved_id_expr("s.end_user_id", "um")
        live_watermark = (
            "WHERE created_at < %(sp_snapshot)s AND source_arrival < %(sp_snapshot)s"
            if self.policy["mode"] == "live" and not self.current_state
            else ""
        )
        # Eligibility can change when only a child changes (including a
        # tombstone). Root timestamps are not the row's dependency watermark.
        dependency_arrival = "s.source_arrival" if row_type == "spans" else "d.arrival"
        dependency_join = (
            ""
            if row_type == "spans"
            else f"INNER JOIN dependency_arrivals AS d ON {row_id} = d.row_id"
        )
        return f"""WITH raw AS (
            SELECT *, {arrival} AS source_arrival FROM {latest}
            {live_watermark}
        ), {", ".join(maps)}, dependency_source AS (
            SELECT s.* EXCEPT(trace_session_id, end_user_id),
                   {canonical_session} AS trace_session_id, {canonical_user} AS end_user_id
            FROM raw AS s
            LEFT JOIN session_map AS sm ON s.trace_session_id = sm.any_id
            LEFT JOIN user_map AS um ON s.end_user_id = um.any_id
        ), sampling_source AS (
            SELECT * FROM dependency_source WHERE is_deleted = 0
        ), dependency_arrivals AS (
            SELECT {row_id} AS row_id, max(s.source_arrival) AS arrival
            FROM dependency_source AS s GROUP BY row_id
        ), eligible AS ({eligible}), projected AS (
            {with_clause}SELECT {row_id} AS row_id, {unit_id} AS unit_id, {rule_expr} AS rule_index,
                   {groups_expr} AS groups, s.start_time AS event_time, s.id AS span_id, {dependency_arrival} AS arrival
            FROM sampling_source AS s {dependency_join}
            WHERE {eligible_key} IN (SELECT {eligible_id} FROM eligible) {output_scope}
              AND s.start_time >= %(sp_start)s AND s.start_time < %(sp_end)s
        ), rows AS (
            SELECT p.row_id AS row_id, argMin(p.unit_id, tuple(p.event_time, p.span_id)) AS unit_id,
                   min(p.rule_index) AS rule_index,
                   argMin(p.groups, tuple(p.rule_index, p.event_time, p.span_id)) AS groups,
                   min(p.event_time) AS event_time, max(p.arrival) AS arrival
            FROM projected AS p WHERE p.row_id != '' AND p.row_id != '00000000-0000-0000-0000-000000000000'{bounds_check}
            GROUP BY p.row_id
        ), units AS (
            SELECT r.unit_id AS unit_id, min(r.rule_index) AS rule_index,
                   argMin(r.groups, tuple(r.rule_index, r.event_time, r.row_id)) AS groups,
                   count() AS evaluation_rows
            FROM rows AS r WHERE r.unit_id != '' GROUP BY r.unit_id
        )"""

    def _classified(self) -> str:
        source = self._source()
        rules = [*self.policy["strata"], self.policy["default"]]
        names = [self.bind(rule.get("name", "default")) for rule in rules]
        rule_name = self._rule_case(names)
        rates = self._rule_case(
            [self.bind(rule.get("rate", 100) / 100) for rule in rules]
        )
        live_selected = self._live_selected(rules)
        target = []
        for rule in rules:
            count = (
                f"toUInt64({self.bind(rule['target_n'])})"
                if "target_n" in rule
                else f"toUInt64(intDiv(toUInt128(population_size) * toUInt128({self.bind(rate_units(rule.get('rate', 100)))}) + toUInt128({RATE_DENOMINATOR - 1}), toUInt128({RATE_DENOMINATOR})))"
            )
            if "rare_below" in rule:
                count = f"if(population_size <= {self.bind(rule['rare_below'])}, population_size, {count})"
            cap = (
                f"toUInt64({self.bind(rule['max_n'])})"
                if "max_n" in rule
                else "population_size"
            )
            target.append(
                f"least(population_size, {cap}, greatest(toUInt64({self.bind(rule.get('min_n', 0))}), {count}))"
            )
        k = self._rule_case(target)
        overrides = []
        for identity, quota in self.policy.get("cell_quotas", {}).items():
            overrides.extend(
                [
                    f"stratum = {self.bind(identity)}",
                    f"least(population_size, toUInt64({self.bind(quota)}))",
                ]
            )
        if overrides:
            k = f"multiIf({', '.join([*overrides, k])})"
        if self.policy["mode"] == "closed":
            probability, selected = (
                "toFloat64(sample_size) / population_size",
                "ordinal <= sample_size",
            )
        else:
            probability, selected = rates, live_selected
        labelled = f"""{source}, labelled AS (
            SELECT *, toJSONString(tuple({rule_name}, groups)) AS stratum,
                   hex(SHA256(concat(%(sp_seed)s, ':', unit_id))) AS unit_hash FROM units
        )"""
        if self.policy["mode"] == "live":
            return (
                labelled
                + f", classified AS (SELECT *, {probability} AS inclusion_probability, {selected} AS selected FROM labelled)"
            )
        order = "unit_hash, unit_id"
        start = self.policy.get("prn_start", 0)
        if start:
            # Read the hash circle from the start point: hashes at or after it
            # first (ascending), then the wrapped ones. Equal to ordering by
            # (hash - start) mod 2**256, the portable reference.
            begin = self.bind(f"{prn_start_offset(start):065X}")
            order = f"concat('0', unit_hash) < {begin}, unit_hash, unit_id"
        return f"""{labelled}, ranked AS (
            SELECT *, count() OVER (PARTITION BY stratum) AS population_size,
                   row_number() OVER (PARTITION BY stratum ORDER BY {order}) AS ordinal
            FROM labelled
        ), sized AS (SELECT *, {k} AS sample_size FROM ranked), classified AS (
            SELECT *, {probability} AS inclusion_probability, {selected} AS selected FROM sized
        )"""

    def members(self) -> tuple[str, dict]:
        if self.policy["mode"] != "closed":
            raise ValueError("Frozen membership requires a closed sampling window.")
        ctes = self._classified()
        return (
            ctes
            + " SELECT unit_id, stratum, inclusion_probability, population_size FROM classified WHERE selected",
            self.params,
        )

    def rows(
        self,
        *,
        arrival_floor: datetime | None = None,
        unit_ids: list[str] | None = None,
    ) -> tuple[str, dict]:
        self.live_floor = arrival_floor if self.policy["mode"] == "live" else None
        member_units: list[str] | None = None
        if unit_ids is not None:
            from tracer.services.eval_tasks.sampling.unit_scope import unit_batches

            identities = list(dict.fromkeys(str(unit) for unit in unit_ids))
            if (
                self.policy["mode"] != "closed"
                or not identities
                or len(list(unit_batches(identities))) != 1
            ):
                raise ValueError("Member expansion requires one bounded closed page.")
            # Push the page's units into every physical read; the exact
            # canonical membership test below still runs after latest replay.
            self.member_unit_ids = member_units = identities
        ctes = self._source() if self.policy["mode"] == "closed" else self._classified()
        predicates = ["r.unit_id != ''"]
        if member_units is not None:
            self.params["sp_member_units"] = tuple(member_units)
            predicates.append("r.unit_id IN %(sp_member_units)s")
        if arrival_floor is not None:
            self.params["sp_floor"] = arrival_floor
            arrival = "r.arrival >= %(sp_floor)s"
            if self.policy["mode"] == "closed":
                score_cte, score_rows = self._changed_annotation_rows(arrival_floor)
                if score_rows:
                    ctes += score_cte
                    arrival = f"({arrival} OR r.row_id IN ({score_rows}))"
            predicates.append(arrival)
        predicate = "WHERE " + " AND ".join(predicates)
        if self.policy["mode"] == "closed":
            # Frozen membership/probabilities come from PostgreSQL. Never rank
            # a new first-N population on subsequent polls.
            return (
                ctes
                + f" SELECT r.row_id, r.unit_id, '', 0, 0 FROM rows AS r {predicate}",
                self.params,
            )
        return (
            ctes
            + f""" SELECT r.row_id, r.unit_id, c.stratum, c.inclusion_probability, c.selected
            FROM rows AS r INNER JOIN classified AS c ON r.unit_id = c.unit_id {predicate}""",
            self.params,
        )

    def _changed_annotation_rows(self, floor: datetime) -> tuple[str, str]:
        """Map score changes to rows in this frozen member page's span source."""
        from tracer.selectors.eval_tasks.continuous_candidates import (
            _arrival_window_bounds,
            _cdc_arrival_window_sql,
            _trigger_domains,
        )
        from tracer.selectors.eval_tasks.row_resolver import _task_ui_filters
        from tracer.services.clickhouse.v2.id_remap_sql import resolved_id_expr

        filters = _task_ui_filters(self.task.filters, row_type=self.task.row_type)
        _, annotation_dependent = _trigger_domains(
            [
                item
                for item in filters
                if (item.get("filter_config") or {}).get("col_type") != "SPAN_ATTRIBUTE"
            ]
        )
        if not annotation_dependent:
            return "", ""
        self.params.update(_arrival_window_bounds(floor, self.params["sp_snapshot"]))
        window = _cdc_arrival_window_sql("_peerdb_synced_at", "updated_at")
        cte = f""", changed_scores AS (
            SELECT ifNull(toString(trace_id), '') AS score_trace,
                   ifNull(observation_span_id, '') AS score_span, trace_session_id
            FROM model_hub_score WHERE tracer_project_id = %(sp_project)s AND {window}
        )"""
        untraced_spans = """SELECT score_span FROM changed_scores
            WHERE score_span != ''
              AND score_trace IN ('', '00000000-0000-0000-0000-000000000000')"""
        if self.task.row_type == "spans":
            # An explicit (trace, span) identifies that pair. Only a score
            # without a span uses the trace's root as its target.
            return (
                cte,
                f"""SELECT s.id FROM sampling_source AS s
                WHERE s.id IN ({untraced_spans})
                   OR (s.trace_id, s.id) IN (
                       SELECT score_trace, score_span FROM changed_scores
                       WHERE score_span != '')
                   OR (s.parent_span_id = '' AND s.trace_id IN (
                       SELECT score_trace FROM changed_scores WHERE score_span = ''))""",
            )

        traces = """SELECT score_trace FROM changed_scores
            WHERE score_trace NOT IN ('', '00000000-0000-0000-0000-000000000000')"""
        span_traces = f"""SELECT trace_id FROM raw
            WHERE is_deleted = 0 AND id IN ({untraced_spans})"""
        if self.task.row_type == "traces":
            return cte, f"{traces} UNION ALL {span_traces}"

        session = resolved_id_expr("sc.trace_session_id", "sm")
        sessions = f"""SELECT {session} FROM changed_scores AS sc
            LEFT JOIN session_map AS sm ON sc.trace_session_id = sm.any_id
            WHERE sc.trace_session_id IS NOT NULL"""
        # A child identifies its trace even when only the root carries the
        # canonical session ID. Use the same roots as the session filter.
        return (
            cte,
            f"""SELECT toString(s.trace_session_id)
            FROM sampling_source AS s WHERE s.parent_span_id = '' AND (
                s.trace_session_id IN ({sessions}) OR s.trace_id IN ({traces})
                OR s.trace_id IN ({span_traces}))""",
        )

    def live_member_decisions(self, unit_ids: list[str]) -> tuple[str, dict]:
        """Classify only new candidate units across their full eligible snapshot.

        Event-day discovery never determines a unit's final stratum. Candidate
        identities and parameter bytes are finite; unit aggregation, earliest
        group witness and hash selection remain entirely inside ClickHouse.
        """
        from tracer.services.eval_tasks.sampling.unit_scope import unit_batches

        identities = list(dict.fromkeys(unit_ids))
        if (
            self.policy["mode"] != "live"
            or not identities
            or len(identities) > BATCH_SIZE
            or len(list(unit_batches(identities))) != 1
        ):
            raise ValueError("Live decisions require one bounded candidate-unit page.")
        self._live_proof_window()
        self.proof_unit_ids = identities
        self.params["sp_new_units"] = tuple(identities)
        source = self._classified()
        return (
            source
            + " SELECT unit_id, stratum, inclusion_probability, selected FROM classified WHERE unit_id IN %(sp_new_units)s",
            self.params,
        )

    def _live_proof_window(self) -> None:
        lookback = self.params["sp_snapshot"] - parse_time(
            self.policy["window"]["start"]
        )
        if lookback > live_proof_max_lookback():
            from tracer.services.eval_tasks.sampling.errors import (
                SamplingProofBoundExceeded,
            )

            # The proof must classify a new contact across its whole eligible
            # history. Refuse rather than certify a classification of a slice.
            raise SamplingProofBoundExceeded(
                "This live policy started more than "
                f"{live_proof_max_lookback().days} days before the current "
                "snapshot, beyond the configured first-admission proof bound. "
                "Start a new live policy with a later start; no partial decision "
                "was saved."
            )
        self.params.proof = True
        self.params.read_settings = live_proof_settings()
        self.live_floor = None
        self.scan_window = {
            "start": self.policy["window"]["start"],
            "end": self.params["sp_snapshot"].isoformat(),
        }
        self.params["sp_start"] = parse_time(self.scan_window["start"])
        self.params["sp_end"] = self.params["sp_snapshot"]

    def live_session_candidates(
        self,
        arrival_floor: datetime | None,
        *,
        limit: int | None = None,
        after: str | None = None,
    ) -> tuple[str, dict]:
        """Discover sessions before applying day-local eligibility or identity.

        A later root can lack the custom ID, or different roots can satisfy
        different filters. Only the full-window replay can decide either.
        """
        predicate = ""
        source = self._source()
        if arrival_floor is not None:
            self.params["sp_floor"] = arrival_floor
            predicate += "AND d.arrival >= %(sp_floor)s"
        if after is not None:
            self.params["sp_after_session"] = after
            predicate += " AND toString(s.trace_session_id) > %(sp_after_session)s"
        if limit is not None:
            self.params["sp_candidate_limit"] = limit
            predicate += " ORDER BY row_id LIMIT %(sp_candidate_limit)s"
        return (
            source
            + f""" SELECT DISTINCT toString(s.trace_session_id) AS row_id
            FROM dependency_source AS s
            INNER JOIN dependency_arrivals AS d ON toString(s.trace_session_id) = d.row_id
            WHERE s.parent_span_id = '' AND s.start_time >= %(sp_start)s
              AND s.start_time < %(sp_end)s
              AND row_id NOT IN ('', '00000000-0000-0000-0000-000000000000') {predicate}""",
            self.params,
        )

    def live_session_rows(self, row_ids: list[str]) -> tuple[str, dict]:
        """Resolve daily discoveries using the full session's earliest root.

        Admission and expansion use this same bounded replay, so neither can
        assign a different contact/user merely because a later day was scanned.
        Unlike pending-row revalidation, this respects the admission watermark.
        """
        identities = tuple(dict.fromkeys(str(value) for value in row_ids))
        if (
            self.policy["mode"] != "live"
            or self.task.row_type != "sessions"
            or not identities
            or len(identities) > BATCH_SIZE
        ):
            raise ValueError("Live session resolution requires 1–1000 session IDs.")
        self._live_proof_window()
        self.proof_row_ids = identities
        source = self._source()
        return (
            source
            + " SELECT r.row_id, r.unit_id, '', 0, 0 FROM rows AS r WHERE r.row_id IN %(sp_current_ids)s AND r.unit_id != ''",
            self.params,
        )

    def current_rows(self, row_ids: list[str]) -> tuple[str, dict]:
        """Exact current-state proof for bounded pending IDs, not an arrival delta.

        Missing rows are negative only after this point-scoped latest replay;
        absence from a poll/selected-unit page alone is never such a proof.
        """
        identities = tuple(dict.fromkeys(str(value) for value in row_ids))
        if not identities or len(identities) > BATCH_SIZE:
            raise ValueError("Pending row proofs require 1–1000 identities.")
        self.proof_row_ids = identities
        self.current_state = True
        self.live_floor = None
        if self.policy["mode"] == "live":
            self.scan_window = {
                "start": self.policy["window"]["start"],
                "end": self.params["sp_snapshot"].isoformat(),
            }
            self.params["sp_start"] = parse_time(self.scan_window["start"])
        source = self._source()
        return (
            source
            + " SELECT r.row_id, r.unit_id FROM rows AS r WHERE r.row_id IN %(sp_current_ids)s",
            self.params,
        )

    def preview(self) -> tuple[str, dict]:
        self.live_floor = None
        ctes = self._classified()
        # One extra cell proves overflow rather than silently truncating strata.
        return (
            ctes
            + """ SELECT stratum, count() AS eligible_units, sum(evaluation_rows) AS eligible_rows,
            sum(inclusion_probability) AS expected_units,
            sum(evaluation_rows * inclusion_probability) AS expected_rows,
            countIf(selected) AS selected_units, sumIf(evaluation_rows, selected) AS selected_rows
            FROM classified GROUP BY stratum ORDER BY stratum LIMIT 1001""",
            self.params,
        )


def native_parameters(params: dict) -> dict:
    """Keep DateTime64 microseconds: native driver datetime escaping truncates."""
    return {
        key: (
            value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        ).strftime("%Y-%m-%d %H:%M:%S.%f")
        if isinstance(value, datetime)
        else value
        for key, value in params.items()
    }


def rendered_statement_bytes(sql: str, params: dict) -> int:
    """Size in native-protocol SQL bytes; never expose SQL or bound values."""
    from clickhouse_driver.context import Context
    from clickhouse_driver.util.escape import escape_params

    from tracer.services.clickhouse.skill_bounds import bind_outer_skill_bounds

    # The sampling transport sends UTC DateTime64 text (not native datetime).
    # This is the driver's own client-side quoting and %-substitution.
    bound = bind_outer_skill_bounds(sql, native_parameters(params))
    escaped = escape_params(bound, Context())
    lengths = {k: len(str(v).encode("utf-8")) for k, v in escaped.items()}

    class CountBinds(dict):
        size = 0

        def __getitem__(self, name: str) -> str:
            self.size += lengths[name]
            return ""

    # Let the native formatter interpret every %(name)s and %% once, but do
    # not allocate an oversized string just to reject it. Repeated page binds
    # are quoted/measured once and charged on every actual substitution.
    binds = CountBinds()
    template = sql % binds
    return len(template.encode("utf-8")) + binds.size


def live_proof_max_lookback() -> timedelta:
    """Configured bound on a live first-admission proof's eligibility span."""

    from django.conf import settings

    days = int(getattr(settings, "EVAL_SAMPLING_LIVE_PROOF_MAX_DAYS", 366))
    if not 1 <= days <= 3660:
        raise ValueError("EVAL_SAMPLING_LIVE_PROOF_MAX_DAYS must be 1-3660.")
    return timedelta(days=days)


def live_proof_settings() -> dict:
    """Read ceiling for one live first-admission proof page."""

    from django.conf import settings

    rows = int(
        getattr(
            settings,
            "EVAL_SAMPLING_LIVE_PROOF_MAX_ROWS",
            cast(int, READ_SETTINGS["max_rows_to_read"]),
        )
    )
    if not 1 <= rows <= cast(int, READ_SETTINGS["max_rows_to_read"]):
        raise ValueError(
            "EVAL_SAMPLING_LIVE_PROOF_MAX_ROWS must not exceed the sampling read ceiling."
        )
    return {"max_rows_to_read": rows}


def stream_query(
    sql: str,
    params: dict,
    *,
    policy: dict | None = None,
    proof: bool = False,
    settings: dict | None = None,
) -> Iterator[list[tuple]]:
    from tracer.services.clickhouse.application_read_policy import (
        application_read_context,
    )
    from tracer.services.clickhouse.v2.query_service import get_v2_query_client
    from tracer.services.eval_tasks.sampling.errors import (
        SamplingStatementTooLarge,
        classify_read_error,
    )

    policy = policy if policy is not None else getattr(params, "policy", None)
    marked = (policy or {}).get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1
    if not marked and len(sql.encode("utf-8")) > cast(
        int, READ_SETTINGS["max_query_size"]
    ):
        # Deterministic for this policy: a request/policy error, never retried
        # and never reported as an outage.
        raise SamplingStatementTooLarge(
            "Sampling query exceeds its compiler budget. Reduce the number of "
            "slices, predicates or group-by attributes."
        )
    proof = proof or bool(getattr(params, "proof", False))
    settings = (
        settings if settings is not None else getattr(params, "read_settings", None)
    )
    read_settings = {**READ_SETTINGS, **(settings or {})}
    if any(
        key in read_settings and read_settings[key] > READ_SETTINGS[key]
        for key in (
            "max_execution_time",
            "max_rows_to_read",
            "max_bytes_to_read",
            "max_memory_usage",
        )
    ):
        raise ValueError("Sampling read settings may only tighten the read budget.")

    # This is an explicitly bounded cohort proof. Outer application mode drops
    # abort caps, so opt out rather than silently losing the selection budget.
    try:
        with application_read_context(enabled=False):
            client = get_v2_query_client()
            if marked:
                limit = (
                    262144
                    if client.server_enforced_readonly
                    and not client.allow_query_settings_with_server_readonly
                    else min(
                        cast(int, READ_SETTINGS["max_query_size"]),
                        cast(int, read_settings["max_query_size"]),
                    )
                )
                if rendered_statement_bytes(sql, params) > limit:
                    raise SamplingStatementTooLarge(
                        "Sampling query exceeds its rendered byte budget. Reduce the "
                        "number of slices, predicates or group-by attributes."
                    )
            with client.execute_read_block_stream(
                sql,
                native_parameters(params),
                timeout_ms=30_000,
                block_size=BATCH_SIZE,
                settings=read_settings,
            ) as blocks:
                yield from blocks
    except Exception as exc:
        typed = classify_read_error(exc, policy=policy, proof=proof)
        if typed is None:
            raise
        raise typed from exc


def live_scan_statement(
    task: EvalTask, policy: dict, ceiling: datetime, floor: datetime | None
) -> tuple[str, dict]:
    """Discover only event days touched by a bounded physical-arrival delta.

    _version is the CH25 ingestion/change clock, including backdated spans;
    event timestamps only choose which partition-sized follow-up reads to run.
    """
    window_start = parse_time(policy["window"]["start"])
    params = {
        "project": str(task.project_id),
        "start": window_start,
        "ceiling": ceiling,
        "ceiling_ns": int(ceiling.timestamp() * 1_000_000) * 1000,
    }
    version_floor = ""
    if floor is not None:
        params["floor_ns"] = int(floor.timestamp() * 1_000_000) * 1000
        version_floor = "AND _version >= %(floor_ns)s"
    if task.row_type == "spans":
        scope = f"_version < %(ceiling_ns)s {version_floor}"
    else:
        # A child's event day need not be its root's day (or even fall in
        # the policy window). Discover root days through all changed spans;
        # each follow-up replays whole traces under the bounded read budget.
        scope = f"""parent_span_id = '' AND trace_id IN (
            SELECT trace_id FROM spans PREWHERE project_id = %(project)s
            AND _version < %(ceiling_ns)s {version_floor}
        )"""
    sql = f"""SELECT toDate(start_time, 'UTC') AS day FROM spans
        PREWHERE project_id = %(project)s AND {scope}
        WHERE start_time >= %(start)s AND start_time < %(ceiling)s
        GROUP BY day ORDER BY day LIMIT 367"""
    if policy.get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1:
        marked = SamplingParams(params)
        marked.policy = policy
        return sql, marked
    return sql, params


def live_scan_windows(
    task: EvalTask, policy: dict, ceiling: datetime, floor: datetime | None
) -> Iterator[dict]:
    sql, params = live_scan_statement(task, policy, ceiling, floor)
    window_start = params["start"]
    days: list[date | str] = []
    for block in stream_query(sql, params):
        days.extend(row[0] for row in block)
        if len(days) > 366:
            raise ValueError(
                "Live catch-up touches more than 366 event days. Narrow the policy start."
            )
    for value in days:
        day = value if isinstance(value, date) else date.fromisoformat(str(value))
        start = datetime.combine(day, time.min, tzinfo=UTC)
        yield {
            "start": max(start, window_start).isoformat(),
            "end": min(start + timedelta(days=1), ceiling).isoformat(),
        }


def sampling_clock() -> datetime:
    """Use the same clock as CH25 physical arrival versions, not the API host."""
    rows = [
        row for block in stream_query("SELECT now64(6, 'UTC')", {}) for row in block
    ]
    if len(rows) != 1 or not isinstance(rows[0][0], datetime):
        raise RuntimeError("Could not resolve the sampling arrival watermark.")
    value = rows[0][0]
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
