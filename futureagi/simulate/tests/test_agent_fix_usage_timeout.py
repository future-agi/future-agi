from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.models import HostedHarnessJob
from simulate.selectors import agent_fix
from simulate.services.hosted_harness import HostedHarnessError


def test_source_run_usage_maps_timeout_error_to_retryable_503() -> None:
    source_run = SimpleNamespace(id=uuid4())

    with patch.object(
        agent_fix, "_read_usage", side_effect=TimeoutError("admission timeout")
    ):
        with pytest.raises(HostedHarnessError) as raised:
            agent_fix.source_run_usage(source_run)  # type: ignore[arg-type]

    assert (
        raised.value.code,
        raised.value.status_code,
        raised.value.retryable,
    ) == ("fix_traces_unreadable", 503, True)
    assert isinstance(raised.value.__cause__, TimeoutError)


def test_check_run_status_marks_usage_unreadable_on_timeout_error() -> None:
    run = SimpleNamespace(
        id=uuid4(),
        state=HostedHarnessJob.State.COMPLETED,
        fix_run=None,
        error_code="",
        error_message="",
    )
    reader = SimpleNamespace(request={})
    parsed_request = SimpleNamespace(
        observes_models=True,
        meters_agent_cost=False,
        excused_sub_goals={},
        variation_parents={},
    )
    empty_qs = MagicMock()
    empty_qs.select_related.return_value.order_by.return_value = []

    with (
        patch.object(
            agent_fix.HostedHarnessExecution.no_workspace_objects,
            "filter",
            return_value=empty_qs,
        ),
        patch.object(agent_fix, "_transcripts", return_value={}),
        patch.object(agent_fix, "_reply_latencies", return_value={}),
        patch.object(agent_fix, "ran_at", return_value=1),
        patch.object(agent_fix, "committed_usd", return_value=0.0),
        patch.object(
            agent_fix.FixRequest, "model_validate", return_value=parsed_request
        ),
        patch.object(
            agent_fix, "_read_usage", side_effect=TimeoutError("admission timeout")
        ),
    ):
        status = agent_fix.check_run_status(run, reader=reader)  # type: ignore[arg-type]

    assert status.usage_unreadable is True
    assert status.records == []
