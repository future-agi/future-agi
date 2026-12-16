"""Pure-row ADD110 omission identities; no database or provider fixtures.

The unit is (target identity, eval config), not the physical span anchor or
retry log. Missing type-specific identities retain the prior fallback order.
"""

from tracer.services.eval_tiles import build_eval_rollup, count_mode_cell

KEY = "fi.trial.after_deadline"


def _row(**overrides):
    row = {
        "span_id": "anchor-1",
        "eval_config_id": "quality",
        "target_type": "span",
        "status": "skipped",
        "skipped_reason": KEY,
        "log_id": "attempt-1",
        "created_at": "2026-01-01T00:00:00Z",
        "span_attributes": {},
    }
    row.update(overrides)
    return row


def _marker(count):
    return {
        "status": "skipped",
        "skipped_reason": KEY,
        "not_assessed_count": count,
    }


def _assert_omissions(rows, count):
    for output_type in ("Pass/Fail", "choices", "score"):
        assert count_mode_cell(rows, output_type, [], {}) == _marker(count)
        rollup = build_eval_rollup(
            rows, {"quality": {"output_type": output_type}}, "root"
        )
        projection = rollup["root"]["evals"][0]
        assert type(projection["not_assessed_count"]) is int
        assert projection["not_assessed_count"] == count
        assert projection["aggregate"] == _marker(count)
        assert projection["spans"] == []


def test_trace_retries_under_different_span_anchors_count_once():
    for anchor in ("span_id", "observation_span_id"):
        first = _row(span_id=None, target_type="trace", trace_id="trace-1")
        first[anchor] = "anchor-a"
        retry = dict(first, log_id="attempt-2", **{anchor: "anchor-b"})
        _assert_omissions([first, retry], 1)


def test_distinct_traces_sharing_a_span_anchor_count_separately():
    for anchor in ("span_id", "observation_span_id"):
        first = _row(span_id=None, target_type="trace", trace_id="trace-1")
        first[anchor] = "shared-anchor"
        second = dict(first, trace_id="trace-2", log_id="attempt-2")
        _assert_omissions([first, second], 2)


def test_session_retries_under_different_span_anchors_count_once():
    for identity in ("session_id", "trace_session_id"):
        for anchor in ("span_id", "observation_span_id"):
            first = _row(span_id=None, target_type="session", trace_id="trace-1")
            first.update({identity: "session-1", anchor: "anchor-a"})
            retry = dict(first, log_id="attempt-2", **{anchor: "anchor-b"})
            _assert_omissions([first, retry], 1)


def test_distinct_sessions_sharing_a_span_anchor_count_separately():
    for identity in ("session_id", "trace_session_id"):
        for anchor in ("span_id", "observation_span_id"):
            first = _row(span_id=None, target_type="session", trace_id="trace-1")
            first.update({identity: "session-1", anchor: "shared-anchor"})
            second = dict(first, log_id="attempt-2", **{identity: "session-2"})
            _assert_omissions([first, second], 2)


def test_session_id_precedes_trace_session_alias_and_span_anchor():
    rows = [
        _row(
            target_type="session",
            session_id="session-1",
            trace_session_id="alias-a",
            span_id="anchor-a",
            trace_id="trace-a",
        ),
        _row(
            target_type="session",
            session_id="session-1",
            trace_session_id="alias-b",
            span_id="anchor-b",
            trace_id="trace-b",
        ),
    ]
    _assert_omissions(rows, 1)


def test_session_identity_aliases_deduplicate_across_anchors():
    rows = [
        _row(target_type="session", session_id="session-1", span_id="anchor-a"),
        _row(
            target_type="session",
            trace_session_id="session-1",
            span_id="anchor-b",
            log_id="attempt-2",
        ),
    ]
    _assert_omissions(rows, 1)


def test_span_targets_keep_distinct_spans_despite_shared_trace_and_session():
    for anchor in ("span_id", "observation_span_id"):
        first = _row(span_id=None, trace_id="trace-1", session_id="session-1")
        first[anchor] = "span-a"
        second = dict(first, log_id="attempt-2", **{anchor: "span-b"})
        _assert_omissions([first, second], 2)


def test_span_alias_retries_ignore_other_target_identities():
    rows = [
        _row(span_id="span-1", trace_id="trace-a", session_id="session-a"),
        _row(
            span_id=None,
            observation_span_id="span-1",
            trace_id="trace-b",
            session_id="session-b",
            log_id="attempt-2",
        ),
    ]
    _assert_omissions(rows, 1)


def test_span_primary_identity_precedes_observation_alias():
    rows = [
        _row(span_id="span-1", observation_span_id="alias-a"),
        _row(span_id="span-1", observation_span_id="alias-b", log_id="attempt-2"),
    ]
    _assert_omissions(rows, 1)


def test_missing_trace_or_session_identity_keeps_span_anchor_fallback():
    for target_type in ("trace", "session"):
        for missing in (None, ""):
            first = _row(
                target_type=target_type,
                trace_id=missing,
                session_id=missing,
                trace_session_id=missing,
                span_id="anchor-a",
            )
            alias_retry = dict(first, span_id=None, observation_span_id="anchor-a")
            second = dict(first, span_id="anchor-b", log_id="attempt-2")
            _assert_omissions([first, alias_retry, second], 2)


def test_missing_span_identity_keeps_trace_then_session_fallback():
    for target_type in ("span", "trace", None, "legacy"):
        first = _row(span_id=None, target_type=target_type, trace_id="trace-1")
        second = dict(first, trace_id="trace-2")
        assert count_mode_cell([first, first, second], "score", [], {}) == _marker(2)
        for identity in ("session_id", "trace_session_id"):
            first = _row(span_id=None, target_type=target_type, **{identity: "s-1"})
            second = dict(first, **{identity: "s-2"})
            assert count_mode_cell([first, first, second], "score", [], {}) == _marker(
                2
            )


def test_session_without_any_session_or_span_identity_does_not_use_trace():
    rows = [
        _row(span_id=None, target_type="session", trace_id="trace-a"),
        _row(span_id=None, target_type="session", trace_id="trace-b"),
    ]
    assert count_mode_cell(rows, "Pass/Fail", [], {}) == _marker(1)
    rollup = build_eval_rollup(rows, {"quality": {"output_type": "Pass/Fail"}}, "root")
    assert rollup == {"root": {"scope": "trace", "evals": []}}


def test_unknown_or_absent_target_type_keeps_span_first_fallback():
    for target_type in (None, "legacy", "TRACE", "SESSION"):
        first = _row(
            target_type=target_type, trace_id="trace-1", session_id="session-1"
        )
        second = dict(first, span_id="anchor-2")
        _assert_omissions([first, second], 2)
        same_anchor = dict(first, trace_id="trace-2", session_id="session-2")
        _assert_omissions([first, same_anchor], 1)


def test_target_identity_still_includes_eval_config_and_config_alias():
    for target_type in ("trace", "session", "span"):
        first = _row(
            target_type=target_type, trace_id="trace-1", session_id="session-1"
        )
        second = dict(first, eval_config_id="other")
        assert count_mode_cell([first, first, second], "score", [], {}) == _marker(2)
        alias = dict(first, eval_config_id=None, custom_eval_config_id="quality")
        assert count_mode_cell([first, alias], "score", [], {}) == _marker(1)
        rollup = build_eval_rollup(
            [first, first, second],
            {"quality": {"output_type": "score"}, "other": {"output_type": "score"}},
            "root",
        )
        assert [p["not_assessed_count"] for p in rollup["root"]["evals"]] == [1, 1]
        assert [p["eval_config_id"] for p in rollup["root"]["evals"]] == [
            "quality",
            "other",
        ]


def test_canonical_late_rows_use_typed_identity_without_persisted_skip():
    for target_type in ("trace", "session"):
        first = _row(
            target_type=target_type,
            trace_id="trace-1",
            session_id="session-1",
            status="completed",
            skipped_reason=None,
            span_attributes={KEY: True},
            output_bool=True,
        )
        retry = dict(first, span_id="anchor-2", log_id="attempt-2")
        _assert_omissions([first, retry], 1)


def test_mixed_cells_keep_completed_shape_and_projection_omission_count():
    for target_type in ("trace", "session"):
        first = _row(
            target_type=target_type, trace_id="trace-1", session_id="session-1"
        )
        retry = dict(first, span_id="anchor-2", log_id="attempt-2")
        clean = _row(
            span_id="clean", status="completed", skipped_reason=None, output_bool=True
        )
        rows = [first, retry, clean, dict(clean, log_id="clean-retry")]
        assert count_mode_cell(rows, "Pass/Fail", [], {}) == {"pass": 2, "fail": 0}
        projection = build_eval_rollup(
            rows, {"quality": {"output_type": "Pass/Fail"}}, "root"
        )["root"]["evals"][0]
        assert projection["not_assessed_count"] == 1
        assert projection["aggregate"] == {"pass": 1, "fail": 0}
        assert [row["span_id"] for row in projection["spans"]] == ["clean"]
