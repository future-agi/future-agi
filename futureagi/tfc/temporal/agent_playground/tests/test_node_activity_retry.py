"""A retry of the node activity that finds the node RUNNING.

The row alone does not say why a node is RUNNING: the first attempt's worker may
have died, the first attempt may still be alive (a thread cannot be stopped), or
the workflow launched the node twice. So the attempt number says whether this is
a retry, the row is claimed through `started_at`, every final write checks the
claim, and the node's runner says whether a repeat is safe.
"""

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.utils import timezone

from agent_playground.models import ExecutionData, NodeExecution
from agent_playground.models.choices import NodeExecutionStatus, PortDirection
from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.services.engine.output_sink import (
    BaseOutputSink,
    get_sink,
    register_sink,
)
from agent_playground.services.engine.runners.http_request import HttpRequestRunner
from agent_playground.services.engine.runners.llm_prompt import LLMPromptRunner
from tfc.temporal.agent_playground.activities import (
    _claim_node_execution,
    _execute_node_sync,
    _record_node_failed_before_run,
    _take_row,
)
from tfc.temporal.agent_playground.tests.test_node_activity_run_twice import (
    SINKS,
    _node_execution,
    _started_run,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

NOT_SENT_AGAIN = "may have been sent once and was not sent again"


def _calls_counted(runner, hook=None):
    """Replace runner.run with a counting one; `hook` runs inside the call."""
    runner.calls = 0

    def run(config, inputs, execution_context):
        runner.calls += 1
        if hook is not None:
            hook()
        return {out: inputs[inp] for inp, out in config["output_map"].items()}

    runner.run = run
    return runner


class UnansweringRunner(BaseNodeRunner):
    """A runner that does not say whether a repeat is safe."""

    def __init__(self):
        self.calls = 0

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        self.calls += 1
        return {out: inputs[inp] for inp, out in config["output_map"].items()}


class BrokenCheckRunner(UnansweringRunner):
    """A runner whose repeat check raises."""

    def is_repeat_safe(self, config: dict[str, Any]) -> bool:
        raise RuntimeError("repeat check broke")


def _running_node(graph_builder, template_name, config=None):
    """A run whose node A is RUNNING since a minute ago, as after a lost worker."""
    version, execution, topology_data = _started_run(
        graph_builder, template_name, config
    )
    started = timezone.now() - timedelta(minutes=1)
    NodeExecution.no_workspace_objects.filter(
        graph_execution=execution, node=version.nodes.get(name="A")
    ).update(status=NodeExecutionStatus.RUNNING, started_at=started)
    return version, execution, topology_data, started


def _attempt(version, execution, topology_data, attempt, sinks=SINKS):
    return _execute_node_sync(
        str(execution.id),
        str(version.id),
        str(version.nodes.get(name="A").id),
        output_sink_configs=sinks,
        topology_data=topology_data,
        attempt=attempt,
    )


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_attempt_two_on_a_running_post_or_patch_node_does_not_send_it_again(
    graph_builder, method
):
    runner = _calls_counted(HttpRequestRunner())
    register_runner("http_template", runner)
    version, execution, topology_data, _ = _running_node(
        graph_builder, "http_template", {"method": method, "url": "https://x.test"}
    )

    result = _attempt(version, execution, topology_data, attempt=2)

    assert runner.calls == 0
    assert result["status"] == "FAILED"
    assert "interrupted" in result["error"]
    assert NOT_SENT_AGAIN in result["error"]
    row = _node_execution(execution, version, "A")
    assert row.status == NodeExecutionStatus.FAILED
    assert row.error_message == result["error"]


@pytest.mark.parametrize(
    ("runner_class", "config"),
    [
        (LLMPromptRunner, {}),
        (HttpRequestRunner, {"method": "GET", "url": "https://x.test"}),
    ],
    ids=["prompt", "get"],
)
def test_attempt_two_on_a_running_node_that_is_safe_to_repeat_runs_it_once(
    graph_builder, runner_class, config
):
    runner = _calls_counted(runner_class())
    register_runner("repeatable_template", runner)
    version, execution, topology_data, _ = _running_node(
        graph_builder, "repeatable_template", config
    )

    result = _attempt(version, execution, topology_data, attempt=2)

    assert runner.calls == 1
    assert result["status"] == "SUCCESS"
    assert _node_execution(execution, version, "A").status == (
        NodeExecutionStatus.SUCCESS
    )


def test_attempt_one_on_a_running_node_is_a_second_launch_and_changes_nothing(
    graph_builder,
):
    runner = _calls_counted(LLMPromptRunner())
    register_runner("repeatable_template", runner)
    version, execution, topology_data, started = _running_node(
        graph_builder, "repeatable_template"
    )

    result = _attempt(version, execution, topology_data, attempt=1)

    assert runner.calls == 0
    assert result["status"] == "FAILED"
    assert "second launch" in result["error"]
    row = _node_execution(execution, version, "A")
    assert row.status == NodeExecutionStatus.RUNNING
    assert row.started_at == started
    assert row.error_message is None
    assert get_sink("mock_sink").calls == []


def test_an_attempt_that_lost_the_claim_writes_nothing(graph_builder):
    version, execution, topology_data, _ = _running_node(
        graph_builder, "repeatable_template"
    )
    taken_at = timezone.now()

    def another_attempt_takes_the_row():
        NodeExecution.no_workspace_objects.filter(
            graph_execution=execution, node=version.nodes.get(name="A")
        ).update(started_at=taken_at)

    runner = _calls_counted(LLMPromptRunner(), hook=another_attempt_takes_the_row)
    register_runner("repeatable_template", runner)

    result = _attempt(version, execution, topology_data, attempt=2)

    assert runner.calls == 1
    assert result["status"] == "FAILED"
    row = _node_execution(execution, version, "A")
    assert row.status == NodeExecutionStatus.RUNNING
    assert row.started_at == taken_at
    assert not ExecutionData.no_workspace_objects.filter(
        node_execution=row, port__direction=PortDirection.OUTPUT
    ).exists()
    assert get_sink("mock_sink").calls == []


def test_an_attempt_that_lost_the_claim_to_one_that_finished_returns_its_record(
    graph_builder,
):
    version, execution, topology_data, _ = _running_node(
        graph_builder, "repeatable_template"
    )

    def another_attempt_takes_the_row_and_finishes_it():
        NodeExecution.no_workspace_objects.filter(
            graph_execution=execution, node=version.nodes.get(name="A")
        ).update(
            status=NodeExecutionStatus.SUCCESS,
            started_at=timezone.now(),
            completed_at=timezone.now(),
        )

    runner = _calls_counted(
        LLMPromptRunner(), hook=another_attempt_takes_the_row_and_finishes_it
    )
    register_runner("repeatable_template", runner)

    result = _attempt(version, execution, topology_data, attempt=2)

    # The node succeeded, so reporting this attempt as FAILED would fail a run
    # whose node ran.  Nothing of this attempt is written.
    assert runner.calls == 1
    assert result["status"] == "SUCCESS"
    assert _node_execution(execution, version, "A").status == (
        NodeExecutionStatus.SUCCESS
    )
    assert get_sink("mock_sink").calls == []


def test_a_retry_that_loses_the_claim_itself_to_one_that_finished_returns_its_record(
    graph_builder,
):
    version, execution, topology_data, _ = _running_node(
        graph_builder, "repeatable_template"
    )
    node_id = str(version.nodes.get(name="A").id)
    stale = _node_execution(execution, version, "A")
    NodeExecution.no_workspace_objects.filter(pk=stale.pk).update(
        status=NodeExecutionStatus.FAILED, error_message="it failed"
    )
    real_first = QuerySet.first
    reads = []

    def first_that_serves_the_row_as_it_was(self):
        reads.append(1)
        return stale if len(reads) == 1 else real_first(self)

    with patch.object(QuerySet, "first", first_that_serves_the_row_as_it_was):
        row, _was_running, early = _claim_node_execution(str(execution.id), node_id, 2)

    # The update found the row changed, and it reads FAILED now: its record is
    # returned, with its error.
    assert row is None
    assert early["status"] == "FAILED"
    assert early["error"] == "it failed"


class DatabaseErrorSink(BaseOutputSink):
    """A sink whose store() fails with a database error."""

    def store(self, context) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM table_that_does_not_exist")


def test_a_sink_with_a_database_error_does_not_stop_the_status_write(graph_builder):
    register_sink("database_error_sink", DatabaseErrorSink())
    version, execution, topology_data = _started_run(graph_builder)

    result = _execute_node_sync(
        str(execution.id),
        str(version.id),
        str(version.nodes.get(name="A").id),
        output_sink_configs=[{"name": "database_error_sink", "config": {}}],
        topology_data=topology_data,
        attempt=1,
    )

    assert result["status"] == "SUCCESS"
    assert _node_execution(execution, version, "A").status == (
        NodeExecutionStatus.SUCCESS
    )


def test_of_two_retries_that_saw_the_same_running_row_only_one_takes_it(
    graph_builder,
):
    version, execution, topology_data, started = _running_node(
        graph_builder, "repeatable_template"
    )
    seen_by_both = _node_execution(execution, version, "A")
    seen_by_other = _node_execution(execution, version, "A")

    first = _take_row(seen_by_both)
    second = _take_row(seen_by_other)

    # The second retry read the row before the first changed it: it loses at
    # the claim itself, not only at its final write.
    assert first is not None
    assert first.started_at > started
    assert second is None
    assert _node_execution(execution, version, "A").started_at == first.started_at


def test_a_repeat_check_that_raises_fails_the_node_with_its_own_error(graph_builder):
    runner = BrokenCheckRunner()
    register_runner("broken_check_template", runner)
    version, execution, topology_data, _ = _running_node(
        graph_builder, "broken_check_template"
    )

    result = _attempt(version, execution, topology_data, attempt=2)

    # The error is the check's own, not the "was interrupted" text a swallowed
    # error would give: nobody can tell from that text that the check broke.
    assert runner.calls == 0
    assert result["status"] == "FAILED"
    assert "repeat check broke" in result["error"]
    assert "interrupted" not in result["error"]
    row = _node_execution(execution, version, "A")
    assert row.status == NodeExecutionStatus.FAILED
    assert row.error_message == result["error"]


def test_a_runner_that_does_not_answer_is_not_repeated(graph_builder):
    runner = UnansweringRunner()
    register_runner("unanswering_template", runner)
    version, execution, topology_data, _ = _running_node(
        graph_builder, "unanswering_template"
    )

    result = _attempt(version, execution, topology_data, attempt=2)

    assert runner.calls == 0
    assert result["status"] == "FAILED"
    assert NOT_SENT_AGAIN in result["error"]


def test_the_claim_returned_is_the_one_written_not_a_later_attempts(graph_builder):
    version, execution, topology_data, _ = _running_node(
        graph_builder, "repeatable_template"
    )
    seen = _node_execution(execution, version, "A")
    written = []
    real_update = QuerySet.update

    def update_then_let_the_next_attempt_take_the_row(self, **values):
        changed = real_update(self, **values)
        if not written:
            row = _node_execution(execution, version, "A")
            written.append(row.started_at)
            assert _take_row(row) is not None
        return changed

    with patch.object(
        QuerySet, "update", update_then_let_the_next_attempt_take_the_row
    ):
        first = _take_row(seen)

    # A read after the update would have returned the next attempt's claim, and
    # both attempts would then pass the check on the row.
    assert first.started_at == written[0]
    assert _node_execution(execution, version, "A").started_at != first.started_at


@pytest.mark.parametrize(
    "behind", [timedelta(0), timedelta(seconds=5)], ids=["same-instant", "clock-behind"]
)
def test_a_claim_taken_when_the_clock_is_not_past_started_at_still_changes_it(
    graph_builder, behind
):
    version, execution, topology_data, started = _running_node(
        graph_builder, "repeatable_template"
    )
    seen = _node_execution(execution, version, "A")
    stale = _node_execution(execution, version, "A")

    with patch("django.utils.timezone.now", return_value=started - behind):
        first = _take_row(seen)

    assert first.started_at > started
    assert _node_execution(execution, version, "A").started_at == first.started_at
    # The attempt that saw the old row can no longer take it.
    assert _take_row(stale) is None


@pytest.mark.parametrize(
    "status", [NodeExecutionStatus.RUNNING, NodeExecutionStatus.SUCCESS]
)
def test_recording_an_early_failure_does_not_overwrite_a_row_another_attempt_wrote(
    graph_builder, status
):
    version, execution, topology_data = _started_run(graph_builder)
    node = version.nodes.get(name="A")
    now = timezone.now()
    NodeExecution.no_workspace_objects.filter(
        graph_execution=execution, node=node
    ).update(status=status, started_at=now, completed_at=None, error_message=None)

    # The check for a waiting node ran before the other attempt wrote its row.
    with patch.object(QuerySet, "exists", return_value=False):
        _record_node_failed_before_run(str(execution.id), str(node.id), "early")

    row = _node_execution(execution, version, "A")
    assert row.status == status
    assert row.error_message is None
    assert row.started_at == now
    assert row.completed_at is None


def test_recording_an_early_failure_drops_its_insert_when_another_attempt_inserted_first(
    graph_builder,
):
    version, execution, topology_data = _started_run(graph_builder)
    node = version.nodes.get(name="B")
    now = timezone.now()
    real_update = QuerySet.update

    def update_then_the_other_attempt_inserts(self, **values):
        changed = real_update(self, **values)
        # Between the conditional update, which found no row, and the insert.
        NodeExecution.no_workspace_objects.create(
            graph_execution=execution,
            node=node,
            status=NodeExecutionStatus.RUNNING,
            started_at=now,
        )
        return changed

    with patch.object(QuerySet, "update", update_then_the_other_attempt_inserts):
        _record_node_failed_before_run(str(execution.id), str(node.id), "early")

    row = _node_execution(execution, version, "B")
    assert row.status == NodeExecutionStatus.RUNNING
    assert row.error_message is None
    assert row.started_at == now


@pytest.mark.parametrize("attempt", [1, 2])
def test_a_skipped_node_is_not_run(graph_builder, attempt):
    runner = _calls_counted(LLMPromptRunner())
    register_runner("repeatable_template", runner)
    version, execution, topology_data = _started_run(
        graph_builder, "repeatable_template"
    )
    NodeExecution.no_workspace_objects.filter(
        graph_execution=execution, node=version.nodes.get(name="A")
    ).update(status=NodeExecutionStatus.SKIPPED)

    result = _attempt(version, execution, topology_data, attempt=attempt)

    assert runner.calls == 0
    assert result["status"] == "SKIPPED"
    assert _node_execution(execution, version, "A").status == (
        NodeExecutionStatus.SKIPPED
    )


@pytest.mark.parametrize("attempt", [1, 2])
def test_an_attempt_that_loses_the_insert_race_reads_the_row_again_only_as_a_retry(
    graph_builder, attempt
):
    version, execution, topology_data, started = _running_node(
        graph_builder, "repeatable_template"
    )
    node_id = str(version.nodes.get(name="A").id)
    real_first = QuerySet.first
    reads = []

    def first_that_misses_the_row_once(self):
        reads.append(1)
        return None if len(reads) == 1 else real_first(self)

    with patch.object(QuerySet, "first", first_that_misses_the_row_once):
        row, was_running, early = _claim_node_execution(
            str(execution.id), node_id, attempt
        )

    if attempt == 1:
        # A first attempt that loses the insert is a second launch.
        assert row is None
        assert early["status"] == "FAILED"
        assert "second launch" in early["error"]
    else:
        # A retry sees the row the other attempt wrote and takes it as any
        # RUNNING row it finds.
        assert early is None
        assert was_running
        assert row.started_at > started
