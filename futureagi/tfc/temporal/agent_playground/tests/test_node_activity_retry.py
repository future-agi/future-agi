"""A retry of the node activity that finds the node RUNNING.

The row alone does not say why a node is RUNNING: the first attempt's worker may
have died, the first attempt may still be alive (a thread cannot be stopped), or
the workflow launched the node twice. So the attempt number says whether this is
a retry, the row is claimed through `started_at`, every final write checks the
claim, and the node's runner says whether a repeat is safe.
"""

from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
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
from tfc.temporal.agent_playground.activities import _execute_node_sync, _take_row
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
