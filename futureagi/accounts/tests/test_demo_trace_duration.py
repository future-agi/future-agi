"""Regression test for seeded demo trace duration in user_onboard."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from accounts.user_onboard import create_observation_spans


def test_create_observation_spans_stamps_realistic_26_877s_duration():
    captured_spans = []

    def fake_bulk_create(objs):
        captured_spans.extend(list(objs))

    project = SimpleNamespace(id="proj-1", trace_type="observe")
    trace = SimpleNamespace(id="trace-1")
    org = SimpleNamespace(id="org-1")

    with (
        patch(
            "accounts.user_onboard.EvalTemplate.no_workspace_objects.filter",
            return_value=[],
        ),
        patch("accounts.user_onboard.CustomEvalConfig.objects.bulk_create"),
        patch(
            "accounts.user_onboard.ObservationSpan",
            side_effect=lambda **kwargs: SimpleNamespace(**kwargs),
        ),
        patch(
            "accounts.user_onboard.ObservationSpan.objects.bulk_create",
            side_effect=fake_bulk_create,
        ),
        patch("accounts.user_onboard.EvalLogger.objects.bulk_create"),
    ):
        create_observation_spans(
            project=project,
            trace=trace,
            organization=org,
            project_version=None,
            publish=False,
        )

    assert len(captured_spans) > 1
    root = captured_spans[0]
    assert root.name == "SQL Agent Executor"
    duration = root.end_time - root.start_time
    assert duration == timedelta(milliseconds=26877)
    for child in captured_spans[1:]:
        assert child.start_time >= root.start_time
        assert child.end_time <= root.end_time
        assert child.end_time >= child.start_time
