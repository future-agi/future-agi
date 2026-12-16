"""
v2 VoiceCallList query builder — targets the CH 25.3 spans schema.

Subclass + post-rewrite. Voice calls are LLM agent calls with a specific
attribute shape (call.total_turns, call.talk_ratio, etc.) — these live in
`attrs_number` in v2 (was `span_attr_num` in v1) and are queried heavily
by the voice observability surface. `V2RewriteMixin` routes every inherited
`build*` method's SQL through the v2 rewriter at one boundary.

`build_eval_query` pins the direct-write eval table; `build_annotation_query`
reads `model_hub_score`. Both are excluded from the span-schema token rewrite
because neither query targets `spans`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings

from tracer.selectors.filter_seed_width import (
    EmptyDensityEstimate,
    FilterSeedWidthPolicy,
)
from tracer.services.clickhouse.list_cursor import MAX_CURSOR_WITNESS_SLACK_HOURS
from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VAPI_PHONE_NUMBERS,
    VoiceCallFilterBuilder,
    VoiceCallListQueryBuilder,
    simulator_call_sql,
)
from tracer.services.clickhouse.v2.query_builders._rewrite import V2RewriteMixin
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    _TraceListQueryBuilderV2Core,
    _TraceRootReplayV2,
)
from tracer.utils.late_span import ch_not_late_predicate


class VoiceCallFilterBuilderV2(ClickHouseFilterBuilderV2):
    """CH25 compiler carrying only the voice-list normalized aliases."""

    VOICE_SYSTEM_METRIC_EXPRS = VoiceCallFilterBuilder.VOICE_SYSTEM_METRIC_EXPRS
    VOICE_SYSTEM_METRIC_STR_MAP = VoiceCallFilterBuilder.VOICE_SYSTEM_METRIC_STR_MAP
    VOICE_SYSTEM_METRIC_STR_EXPRS = VoiceCallFilterBuilder.VOICE_SYSTEM_METRIC_STR_EXPRS


class _VoiceTraceReplayBuilder(_TraceRootReplayV2, TraceListQueryBuilder):
    """Use the CH25 physical winner for voice membership and page content."""

    def _root_replay_content_fields(self) -> list[tuple[str, str]]:
        # String overflow is already JSON text; toJSONString would quote it again.
        # toString also serializes native JSON, preserving nested call metadata.
        return [
            ("provider", "provider"),
            (
                "concat('{', arrayStringConcat(arrayMap("
                "kv -> concat(toJSONString(kv.1), ':', kv.2), "
                "arrayFilter(kv -> kv.1 != 'call_logs', "
                "JSONExtractKeysAndValuesRaw(toString(attributes_extra)))), ','), '}')",
                "span_attributes",
            ),
            ("mapFilter((k, v) -> k != 'call_logs', attrs_string)", "attrs_string"),
            ("attrs_number", "attrs_number"),
            ("attrs_bool", "attrs_bool"),
            # The span metadata, read as JSON text (``toJSONString``) for the
            # simulation call link the voice-call detail also reads there.
            ("metadata", "metadata"),
        ]

    def _root_replay_content_extra_select(self) -> list[str]:
        return ["root_span_id AS span_id"]

    def _root_replay_content_join_sql(self) -> str:
        return ""


class VoiceCallListQueryBuilderV2(V2RewriteMixin, VoiceCallListQueryBuilder):
    """Drop-in v2 VoiceCallList builder."""

    _v2_rewrite_exclude = frozenset({"build_eval_query", "build_annotation_query"})
    _FILTER_BUILDER_CLS = VoiceCallFilterBuilderV2
    _NORMAL_TIME_WHERE = (
        "AND start_time >= %(start_date)s AND start_time < %(end_date)s"
    )

    def __init__(
        self,
        project_id: str,
        page_number: int = 0,
        page_size: int = settings.VOICE_LIST_DEFAULT_PAGE_SIZE,
        filters: list[dict] | None = None,
        eval_config_ids: list[str] | None = None,
        remove_simulation_calls: bool = False,
        annotation_label_ids: list[str] | None = None,
        eval_filter_metadata: dict[str, Any] | None = None,
        bounded_internal_scan: bool = False,
        bounded_identity_only: bool = False,
        bounded_sampling_salt: str | None = None,
        bounded_sampling_rate: float | None = None,
        eval_count_mode: bool = False,
        *,
        exclude_late_spans: bool = False,
        **kwargs: Any,
    ) -> None:
        self._exclude_late_spans = exclude_late_spans
        super().__init__(
            project_id=project_id,
            page_number=page_number,
            page_size=page_size,
            filters=filters,
            eval_config_ids=eval_config_ids,
            remove_simulation_calls=remove_simulation_calls,
            annotation_label_ids=annotation_label_ids,
            eval_filter_metadata=eval_filter_metadata,
            bounded_internal_scan=bounded_internal_scan,
            bounded_identity_only=bounded_identity_only,
            bounded_sampling_salt=bounded_sampling_salt,
            bounded_sampling_rate=bounded_sampling_rate,
            eval_count_mode=eval_count_mode,
            **kwargs,
        )

    def _voice_current_state_source_sql(
        self, alias: str, *, scope_sql: str, consumer_sql: str
    ) -> str:
        # Reuse CH25's packed winner, full physical key and nested unpacking.
        # Calling the private source hook avoids a second public SQL rewrite.
        source_builder = SpanListQueryBuilderV2(
            project_id=self.project_id, project_ids=self.project_ids
        )
        source_builder.TABLE = self.TABLE
        return source_builder._latest_state_source_sql(
            alias, scope_sql=scope_sql, consumer_sql=consumer_sql
        )

    def _apply_bounded_voice_constraints(
        self, query: str, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        if self._exclude_late_spans and query:
            candidate_trace_ids = params.get("candidate_trace_ids")
            if not isinstance(candidate_trace_ids, (list, tuple)) or not (
                1 <= len(candidate_trace_ids) <= 1_000
            ):
                raise ValueError(
                    "voice classifier requires finite candidate identities"
                )

            not_late_sql, late_params = ch_not_late_predicate("late_voice_root")
            identity_scope = (
                "AND (toString(project_id), trace_id) IN %(candidate_trace_identities)s"
                if "candidate_trace_identities" in params
                else ""
            )
            root_source = self._voice_current_state_source_sql(
                "late_voice_root",
                scope_sql=f"""{self.project_filter_sql()}
                    AND trace_id IN %(candidate_trace_ids)s
                    {identity_scope}""",
                consumer_sql=f"{not_late_sql} attrs_bool attrs_string",
            )
            # Identity-only single-project results omit project_id; their
            # project coordinate is the bound scope, not a globally unique ID.
            project_identity = (
                "elected_voice_root.project_id"
                if self.project_ids is not None
                else "%(project_id)s"
            )
            # Do not add the late predicate to the delegate's root election.
            # Join back to that exact physical winner, including its version
            # and corrected timestamp, so a healthy sibling cannot replace it.
            # No outer batch cap: retain every result field and candidate slot.
            query = f"""
            SELECT elected_voice_root.*
            FROM ({query}) AS elected_voice_root
            INNER JOIN {root_source}
                ON late_voice_root.project_id = {project_identity}
                AND late_voice_root.trace_id = elected_voice_root.trace_id
                AND late_voice_root.id = elected_voice_root.root_span_id
                AND late_voice_root.observation_type = elected_voice_root._root_observation_type
                AND late_voice_root.service_name = elected_voice_root._root_service_name
                AND toStartOfHour(late_voice_root.start_time) = elected_voice_root._root_start_hour
                AND late_voice_root._version = elected_voice_root._root_version
                AND late_voice_root.start_time = elected_voice_root.start_time
            WHERE late_voice_root.is_deleted = 0
                AND {not_late_sql}
            ORDER BY elected_voice_root.start_time DESC, elected_voice_root.trace_id DESC
            """
            params = {**params, **late_params}

        # Eligibility precedes the inherited simulator/sampling wrappers and
        # their complete-envelope limits. Disabled callers keep their old SQL.
        return super()._apply_bounded_voice_constraints(query, params)

    def build_id_query(
        self,
        *,
        created_at_floor: datetime | None = None,
        created_at_ceiling: datetime | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if not self._exclude_late_spans:
            return super().build_id_query(
                created_at_floor=created_at_floor,
                created_at_ceiling=created_at_ceiling,
            )

        start_date, end_date = self.parse_time_range(self.filters)
        params = {**self.params, "start_date": start_date, "end_date": end_date}
        fb = self._FILTER_BUILDER_CLS(
            eval_count_mode=self.eval_count_mode,
            table=self.TABLE,
            annotation_label_ids=self.annotation_label_ids,
            project_id=self.project_id,
            project_ids=self.project_ids,
            score_date_scope=created_at_floor is None,
            eval_filter_metadata=self.eval_filter_metadata,
        )
        extra_where, extra_params = fb.translate(self.filters)
        params.update(extra_params)
        filter_fragment = f"AND {extra_where}" if extra_where else ""
        not_late_sql, late_params = ch_not_late_predicate("elected_voice_root")
        params.update(late_params)

        # Only immutable hour coordinates may prune physical replay. Arrival
        # bounds instead apply to the elected current root, with no implicit
        # event-time prefilter that would lose late-arriving conversations.
        source_scope = self.project_filter_sql()
        root_time_where = ""
        arrival_where = ""
        if created_at_floor is None:
            source_scope += """
                AND toStartOfHour(start_time) >= toStartOfHour(toDateTime64(%(start_date)s, 6, 'UTC'))
                AND toStartOfHour(start_time) <= toStartOfHour(toDateTime64(%(end_date)s, 6, 'UTC'))
            """
            root_time_where = self._NORMAL_TIME_WHERE
        else:
            params["created_at_floor"] = created_at_floor
            arrival_where = "AND created_at >= %(created_at_floor)s"
            if created_at_ceiling is not None:
                params["created_at_ceiling"] = created_at_ceiling
                arrival_where += " AND created_at < %(created_at_ceiling)s"
        datetime_predicate, datetime_params = self.bounded_datetime_exclusion_sql(
            self.filters, column="start_time", param_prefix="voice_id_time_exclusion"
        )
        params.update(datetime_params)
        if datetime_predicate:
            root_time_where += f" AND {datetime_predicate}"

        simulation_where = ""
        if self.remove_simulation_calls:
            params["simulator_phone_numbers"] = tuple(VAPI_PHONE_NUMBERS)
            simulator_call = simulator_call_sql(
                provider="provider",
                raw_log_json="JSONExtractRaw(toString(attributes_extra), 'raw_log')",
                raw_log_text="JSONExtractString(toString(attributes_extra), 'raw_log')",
                span_attr_str="attrs_string",
            )
            simulation_where = f"AND NOT ({simulator_call})"

        root_source = self._voice_current_state_source_sql(
            "current_voice_spans",
            scope_sql=source_scope,
            consumer_sql=(
                f"parent_span_id attrs_bool attrs_string {not_late_sql} "
                f"{root_time_where} {arrival_where} {filter_fragment} {simulation_where}"
            ),
        )
        # The inner LIMIT BY elects exactly one live root per project/trace,
        # using the delegate's complete canonical ordering. Conversation and
        # late eligibility are OUTSIDE election; neither can promote a sibling.
        # The caller still owns ID sampling, stable prefix ordering and LIMIT.
        query = f"""
        SELECT id
        FROM (
            SELECT *
            FROM {root_source}
            WHERE is_deleted = 0
                AND (parent_span_id IS NULL OR parent_span_id = '')
                {root_time_where}
            ORDER BY start_time DESC, id DESC, observation_type DESC,
                service_name DESC, toStartOfHour(start_time) DESC
            LIMIT 1 BY project_id, trace_id
        ) AS elected_voice_root
        WHERE observation_type = 'conversation'
            AND {not_late_sql}
            {arrival_where}
            {filter_fragment}
            {simulation_where}
        ORDER BY start_time DESC, trace_id DESC, id DESC, project_id DESC
        """
        return query, params

    def _bounded_delegate(
        self,
        *,
        candidate_full_state: bool = False,
        public_candidate_witness: bool = False,
        trace_builder_cls: type[TraceListQueryBuilder] = _VoiceTraceReplayBuilder,
    ) -> _VoiceTraceReplayBuilder:
        # Share schema-aware logic before this voice builder's sole SQL rewrite.
        # Internal scan policy and the conversation-root predicate stay intact.
        return super()._bounded_delegate(
            candidate_full_state=candidate_full_state,
            public_candidate_witness=public_candidate_witness,
            trace_builder_cls=trace_builder_cls,
        )

    def content_root_identities_for_rows(self, rows):
        return self._bounded_delegate().content_root_identities_for_rows(rows)

    def content_root_rows_match(self, expected, actual) -> bool:
        return self._bounded_delegate().content_root_rows_match(expected, actual)

    def build_content_query(self, span_ids, *, root_identities=None):
        if not span_ids:
            return "", {}
        if not root_identities or any(len(item) != 8 for item in root_identities):
            raise ValueError(
                "v2 voice content replay requires complete root identities"
            )
        if {str(item[2]) for item in root_identities} != set(map(str, span_ids)):
            raise ValueError("v2 voice content replay identity escaped requested spans")
        return self._bounded_delegate().build_content_query(
            list(dict.fromkeys(str(item[1]) for item in root_identities)),
            root_identities=root_identities,
        )

    def _long_text_candidate_delegate(self) -> _TraceListQueryBuilderV2Core | None:
        """Reuse CH25's required long-text plan for public voice pages.

        The legacy finite witness is optional and cannot run when application
        reads disable speculative statement caps. Acquire the exhaustive raw
        text candidates first instead. The existing voice classifier still
        decides latest-state membership and the canonical conversation root.
        """
        if (
            self._bounded_internal_scan
            or self._bounded_identity_only
            or self._bounded_sampling_rate is not None
        ):
            return None
        delegate = self._bounded_delegate(
            public_candidate_witness=True,
            trace_builder_cls=_TraceListQueryBuilderV2Core,
        )
        if (
            delegate._positive_exact_end_user_seed_filter() is not None
            or delegate._positive_relational_seed_filter() is not None
            or TraceListQueryBuilder._public_scalar_candidate_seed_plan(delegate)
            is not None
            or delegate._public_long_text_candidate_seed_plan() is None
        ):
            return None
        return delegate

    def _short_text_candidate_delegate(self) -> _TraceListQueryBuilderV2Core | None:
        """Reuse CH25's short exact-string seed lane for public voice pages.

        The sibling of ``_long_text_candidate_delegate`` for the other typed
        string regime. A short literal anchors no ``LIKE`` index, but exact
        membership carries the compiler's value companion over
        ``mapValues(span_attr_str)``, which is a necessary condition and may
        therefore prune raw granules; the unbounded latest-state classifier
        still decides membership and still re-applies the conversation-root
        invariant, which also rides in the delegate's own filters and in the
        seed statement's root predicate.

        Because the delegate is a ``_TraceListQueryBuilderV2Core`` the row
        budget, the density probe and the witness envelope arrive with it. The
        hooks below forward to it so the bounded selector reaches them by its
        normal duck typing, with no voice branch in the selector.

        One delegate answer is deliberately NOT forwarded:
        ``recommended_filter_query_timeout_ms``. See that method on
        ``VoiceCallListQueryBuilder`` - a smaller per-statement number is
        measurably inert on this read path and costs a page wherever a
        statement deadline is enforced, so the whole request wall stays the
        answer for this lane too.

        ``_uses_short_text_candidate_seed`` is the whole admission test: it is
        true only when no legacy scalar, long-text, end-user or relational seed
        plan applies, which is exactly the set this delegate must not displace.
        """

        if (
            self._bounded_internal_scan
            or self._bounded_identity_only
            or self._bounded_sampling_rate is not None
        ):
            return None
        delegate = self._bounded_delegate(
            public_candidate_witness=True,
            trace_builder_cls=_TraceListQueryBuilderV2Core,
        )
        if not delegate._uses_short_text_candidate_seed():
            return None
        delegate.pin_filter_seed_witness_slack_hours(self._voice_witness_slack_hours())
        return delegate

    def _voice_witness_slack_hours(self) -> int:
        """The witness slack a voice seed statement runs with.

        Voice is not the trace list, and the difference is where the value
        lives. A conversation's ``call.*`` attributes are written by the span
        that CLOSES the call, so a long call's only matching witness can start
        many hours after its root - the exact case the trace list's approved
        one-hour envelope would drop from a filtered page. Voice therefore
        reads its own setting, whose default is zero: no envelope is emitted,
        the witness scan stays time-unbounded, and candidacy is byte-identical
        to what voice pages do today. Raising it is an operator decision that
        needs a per-tenant measurement of voice child-witness lag first.

        A running pagination overrides the setting with the slack its first hop
        was minted with, so an operator turning the knob cannot move the
        candidacy boundary underneath a half-published page.
        """

        pinned = getattr(self, "_pinned_voice_witness_slack_hours", None)
        if pinned is not None:
            return pinned
        return int(settings.VOICE_FILTER_TEXT_SEED_WITNESS_SLACK_HOURS)

    def pin_filter_seed_witness_slack_hours(self, hours: int | None) -> None:
        """Hold the slack on THIS builder, not on a throwaway delegate.

        ``_bounded_delegate`` constructs a fresh delegate on every hook call,
        so a pin written onto one of them is gone before the seed statement is
        built. The outer builder is the only object that survives a request, so
        it keeps the pin and stamps it onto every delegate it makes.

        ``None`` clears the pin - what a cursor minted before this field
        existed resolves to - and returns the read to the voice setting.
        """

        if hours is not None and (
            isinstance(hours, bool)
            or not isinstance(hours, int)
            or not 0 <= hours <= MAX_CURSOR_WITNESS_SLACK_HOURS
        ):
            raise ValueError("pinned witness slack is outside the supported range")
        self._pinned_voice_witness_slack_hours = hours

    def filter_seed_witness_slack_hours(self) -> int | None:
        """The slack this read used, for its continuation to carry forward.

        ``None`` whenever the short exact-string lane is not the active plan:
        those voice cursors stay byte-identical to the ones minted before this
        field existed.
        """

        delegate = self._short_text_candidate_delegate()
        return None if delegate is None else delegate.filter_seed_witness_slack_hours()

    def filter_seed_width_policy(self) -> FilterSeedWidthPolicy | None:
        delegate = self._short_text_candidate_delegate()
        return None if delegate is None else delegate.filter_seed_width_policy()

    def supports_filter_seed_density_probe(self) -> bool:
        return self._short_text_candidate_delegate() is not None

    def build_filter_seed_density_probe_query(
        self, *, slice_start: datetime, slice_end: datetime
    ) -> tuple[str, dict[str, Any]]:
        delegate = self._short_text_candidate_delegate()
        if delegate is None:
            raise ValueError("voice seed density probe is unavailable")
        return delegate.build_filter_seed_density_probe_query(
            slice_start=slice_start, slice_end=slice_end
        )

    def filter_seed_density_probe_estimate(
        self,
        rows: Iterable[Mapping[str, Any]],
        columns: Iterable[str] | None = None,
    ) -> int | EmptyDensityEstimate | None:
        delegate = self._short_text_candidate_delegate()
        if delegate is None:
            return None
        return delegate.filter_seed_density_probe_estimate(rows, columns)

    def recommended_filter_initial_slice_width(self) -> timedelta | None:
        # The inherited relation-first rule reads the whole frozen window in one
        # slice, which is the wrong opening for a row-budgeted lane: this one
        # opens at its policy's floor and lets the budget widen it.
        delegate = self._short_text_candidate_delegate()
        if delegate is None:
            return super().recommended_filter_initial_slice_width()
        return delegate.recommended_filter_initial_slice_width()

    def recommended_filter_max_slice_width(self) -> timedelta | None:
        delegate = self._short_text_candidate_delegate()
        if delegate is None:
            return super().recommended_filter_max_slice_width()
        return delegate.recommended_filter_max_slice_width()

    def recommended_filter_classify_batch_size(self) -> int | None:
        # Voice's ten-row batch would spend twenty classifier statements on one
        # full seed slice. The seed lane's own rule sizes the batch to the
        # ordered prefix the page must prove, plus a quarter.
        delegate = self._short_text_candidate_delegate()
        if delegate is None:
            return super().recommended_filter_classify_batch_size()
        return delegate.recommended_filter_classify_batch_size()

    def recommended_filter_max_query_count(self) -> int | None:
        """Leave the density probe the headroom it is paid from.

        The inherited hook forwards the candidate-WITNESS delegate's answer,
        which reserves the whole 128-statement read contract for the sparse
        exact-value fallback. On this lane that reservation is not merely
        unused, it is disabling: the selector funds density probes from
        ``query_contract_limit - max_query_count``, so reserving the contract
        leaves an allowance of zero, every probe is refused before it reaches
        the transport, and a width the probe alone can approve is pinned at the
        unprobed four-hour cap for the whole request. Measured offline with the
        product's own budget defaults on an empty 365-day window: 0 probes and
        24 slices of 4 h covering 4 days, against 11 probes and 12 slices
        widening 4 h to 4096 h covering all 365 once the headroom exists.

        Voice does not take the witness-probe path on this shape either -
        ``prefer_filter_candidate_witness_probe_first()`` is False here - so
        the delegate's own answer is the right one, and it is the trace list's:
        no reservation, leaving the selector its 48-statement default and 48
        probes, 96 of the 128 the contract allows. Every off-lane voice shape
        keeps the inherited answer unchanged.
        """

        delegate = self._short_text_candidate_delegate()
        if delegate is None:
            return super().recommended_filter_max_query_count()
        return delegate.recommended_filter_max_query_count()

    def supports_filter_candidate_seed_page(self) -> bool:
        return bool(
            super().supports_filter_candidate_seed_page()
            or self._long_text_candidate_delegate() is not None
            or self._short_text_candidate_delegate() is not None
        )

    def supports_filter_anchor_probe(self) -> bool:
        # A skipped legacy anchor must not replace the required text seed
        # with an unrelated ordered-root scan in the selector's fallback.
        return bool(
            self._long_text_candidate_delegate() is None
            and self._short_text_candidate_delegate() is None
            and super().supports_filter_anchor_probe()
        )

    def build_filter_candidate_seed_page(self, **kwargs):
        if super().supports_filter_candidate_seed_page():
            return super().build_filter_candidate_seed_page(**kwargs)
        delegate = (
            self._long_text_candidate_delegate()
            or self._short_text_candidate_delegate()
        )
        if delegate is None:
            raise ValueError("voice candidate seed is unavailable")
        # Emit legacy tokens through the raw builder, just as the CH25 trace
        # candidate plan does. This voice builder's outer rewrite translates
        # the complete statement exactly once. Child witnesses retain all
        # history; only raw roots are scoped to the requested interval.
        return TraceListQueryBuilder.build_filter_ordered_seed_page(
            delegate,
            **kwargs,
            _positive_scalar_candidate_first=True,
            _restrict_scalar_root_population=True,
        )


__all__ = ["VoiceCallFilterBuilderV2", "VoiceCallListQueryBuilderV2"]
