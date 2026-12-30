"""
Temporal activities for graph execution engine.

These activities handle the individual units of work for executing graphs.
Each activity is idempotent and can be retried safely.

Note: Django ORM is synchronous, so we use otel_sync_to_async to wrap database operations.
This ensures OTel context (trace/span info) is propagated to the sync thread.
"""

from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError, IntegrityError, close_old_connections, transaction
from django.utils import timezone
from temporalio import activity

from tfc.telemetry import otel_sync_to_async
from tfc.temporal.agent_playground.types import (
    AnalyzeGraphInput,
    AnalyzeGraphOutput,
    CollectOutputsInput,
    CollectOutputsOutput,
    ExecuteNodeInput,
    ExecuteNodeOutput,
    ExecuteNodeStandaloneInput,
    ExecuteNodeStandaloneOutput,
    FinalizeGraphExecutionInput,
    FinalizeGraphExecutionOutput,
    FinalizeModuleExecutionInput,
    FinalizeModuleExecutionOutput,
    GetReadyNodesInput,
    GetReadyNodesOutput,
    InjectInputsInput,
    InjectInputsOutput,
    MarkNodeSkippedInput,
    MarkNodeSkippedOutput,
    SetupModuleExecutionInput,
    SetupModuleExecutionOutput,
)
from tfc.temporal.common.heartbeat import Heartbeater

# =============================================================================
# Synchronous Helper Functions (wrapped with otel_sync_to_async in activities)
# =============================================================================


def _fail_run_at_setup(graph_execution_id: str, error: str) -> None:
    """Record a run that ends before its first node as FAILED.

    The workflow returns without finalizing such a run, which would otherwise
    stay pending for good.
    """
    from agent_playground.models import GraphExecution
    from agent_playground.models.choices import GraphExecutionStatus

    try:
        GraphExecution.no_workspace_objects.filter(
            id=UUID(graph_execution_id),
            status__in=(GraphExecutionStatus.PENDING, GraphExecutionStatus.RUNNING),
        ).update(
            status=GraphExecutionStatus.FAILED,
            completed_at=timezone.now(),
            error_message=error,
        )
    except (DatabaseError, ValueError):
        activity.logger.exception("Failed to record failed run %s", graph_execution_id)


def _analyze_graph_sync(graph_version_id: str, graph_execution_id: str = "") -> dict:
    """Synchronous implementation of analyze_graph."""
    close_old_connections()

    try:
        from agent_playground.services.engine import GraphAnalyzer

        topology = GraphAnalyzer.analyze(UUID(graph_version_id))

        topology_data = topology.to_dict()

        # Identify module nodes
        module_node_ids = [
            str(nid) for nid in topology.nodes.keys() if topology.is_module_node(nid)
        ]

        return {
            "graph_version_id": graph_version_id,
            "node_ids": [str(nid) for nid in topology.nodes.keys()],
            "start_node_ids": topology_data["start_node_ids"],
            "end_node_ids": topology_data["end_node_ids"],
            "topological_order": topology_data["topological_order"],
            "module_node_ids": module_node_ids,
            "status": "SUCCESS",
            "topology_data": topology_data,
        }
    except Exception as e:
        activity.logger.exception(f"Failed to analyze graph {graph_version_id}: {e}")
        if graph_execution_id:
            _fail_run_at_setup(graph_execution_id, str(e))
        return {
            "graph_version_id": graph_version_id,
            "node_ids": [],
            "start_node_ids": [],
            "end_node_ids": [],
            "topological_order": [],
            "module_node_ids": [],
            "status": "FAILED",
            "topology_data": {},
            "error": str(e),
        }
    finally:
        close_old_connections()


def _live_related(instance, field_name: str):
    """Return the row ``instance`` points to through ``field_name``, or None
    when ``instance`` is None or that row is missing or deleted."""
    if instance is None:
        return None
    try:
        related = getattr(instance, field_name)
    except ObjectDoesNotExist:
        return None
    if related is None or related.deleted:
        return None
    return related


def _run_links_allowed(graph_execution) -> bool:
    """
    Return whether a run may start, judged by the subgraph links it uses.

    A top-level run needs every link of its version to be usable, with every
    link nested inside, as activation requires (see ``version_links_usable``).
    A child run needs its module node run and parent run to still exist, and
    the parent run's graph to be allowed to run the child's version and every
    link nested inside it (see ``can_reference_graph_version``). A missing or
    deleted linked version is never usable.
    """
    from agent_playground.utils.graph_validation import can_reference_graph_version
    from agent_playground.utils.reference_locks import version_links_usable

    version = graph_execution.graph_version
    if graph_execution.parent_node_execution_id is None:
        return version_links_usable(version.id)
    parent_node_execution = _live_related(graph_execution, "parent_node_execution")
    parent_execution = _live_related(parent_node_execution, "graph_execution")
    if parent_execution is None:
        return False
    owner_graph = parent_execution.graph_version.graph
    return can_reference_graph_version(owner_graph, version)


def _refuse_run(graph_execution) -> dict:
    """
    Mark a run refused at its input step, and the module node run that
    started it, as FAILED with the fixed message. This step stores no input
    and marks nothing as started, so no node runs from it. A run refused on
    a later attempt keeps what an earlier attempt already recorded, such as
    its start time and inputs. Returns the result of the input step.
    """
    from agent_playground.models import GraphExecution, NodeExecution
    from agent_playground.models.choices import (
        GraphExecutionStatus,
        NodeExecutionStatus,
    )
    from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE

    now = timezone.now()
    GraphExecution.no_workspace_objects.filter(id=graph_execution.id).update(
        status=GraphExecutionStatus.FAILED,
        completed_at=now,
        error_message=REFERENCE_NOT_FOUND_MESSAGE,
    )
    parent_node_execution_id = graph_execution.parent_node_execution_id
    if parent_node_execution_id is not None:
        NodeExecution.no_workspace_objects.filter(id=parent_node_execution_id).update(
            status=NodeExecutionStatus.FAILED,
            completed_at=now,
            error_message=REFERENCE_NOT_FOUND_MESSAGE,
        )
    activity.logger.warning(
        f"Run refused before start: graph_execution={graph_execution.id}"
    )
    return _run_refusal(str(graph_execution.id))


def _run_refusal(graph_execution_id: str) -> dict:
    """The result of an input step that refused its run before start."""
    from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE

    return {
        "graph_execution_id": graph_execution_id,
        "all_valid": False,
        "injected_count": 0,
        "status": "FAILED",
        "error": REFERENCE_NOT_FOUND_MESSAGE,
    }


def _load_run(graph_execution_id: str):
    """Return a live run row read from the primary, with the rows its link
    check uses, or None when it is missing or deleted."""
    from agent_playground.models import GraphExecution

    return (
        GraphExecution.no_workspace_objects.using("default")
        .select_related(
            "graph_version__graph",
            "parent_node_execution__graph_execution__graph_version__graph",
        )
        .filter(id=UUID(graph_execution_id))
        .first()
    )


def _inject_inputs_sync(
    graph_execution_id: str,
    graph_version_id: str,
    input_payload: dict,
    topology_data: dict | None = None,
) -> dict:
    """Synchronous implementation of inject_inputs.

    Before any input is stored, the run's subgraph links are checked again
    on the primary (see ``_run_links_allowed``); a run they refuse fails
    with the fixed message. A run refused that way is never started later,
    by a retry or a new attempt, even when its links can be used again by
    then. A run whose row cannot be read gets the same refusal, and nothing
    is written.

    This covers runs refused when they start. When a linked version is
    deleted after its module node set up the inner run, this check is not
    reached: the inner run fails at its analysis step, or is cancelled by
    the delete, and its module node run does not record the fixed message.
    """
    close_old_connections()

    try:
        from agent_playground.models import GraphExecution
        from agent_playground.models.choices import GraphExecutionStatus
        from agent_playground.services.engine import GraphTopology, inject_graph_inputs
        from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE
        from tfc.routers import force_primary

        run = _load_run(graph_execution_id)
        if run is None:
            # The row is gone; it was read from the primary, so this is not a
            # lagging copy. Nothing may start, and no row is updated.
            from tfc.temporal.agent_playground.client import cancel_graph_execution

            cancel_graph_execution(graph_execution_id)
            return _run_refusal(graph_execution_id)
        # Only _refuse_run writes the fixed message onto a run, so a run that
        # carries it stays refused, also after an attempt that had started it.
        refused = (
            run.status == GraphExecutionStatus.FAILED
            and run.error_message == REFERENCE_NOT_FOUND_MESSAGE
        )
        if refused:
            return _run_refusal(graph_execution_id)
        same_version = run.graph_version_id == UUID(graph_version_id)
        with force_primary():
            allowed = same_version and _run_links_allowed(run)
        if not allowed:
            return _refuse_run(run)

        # Child workflows are started by Temporal, not by the client starter.
        # If cancellation preceded that start, stop here before executing nodes.
        live = GraphExecution.no_workspace_objects.filter(id=UUID(graph_execution_id))
        if not live.update(started_at=timezone.now()):
            from tfc.temporal.agent_playground.client import cancel_graph_execution

            cancel_graph_execution(graph_execution_id)
            return {
                "graph_execution_id": graph_execution_id,
                "all_valid": False,
                "injected_count": 0,
                "status": "FAILED",
                "error": "Graph execution no longer exists",
            }

        topology = GraphTopology.from_dict(topology_data)

        result = inject_graph_inputs(
            graph_execution_id=UUID(graph_execution_id),
            topology=topology,
            input_payload=input_payload,
        )

        return {
            "graph_execution_id": graph_execution_id,
            "all_valid": result.all_valid,
            "injected_count": len(result.injected_ports),
            "status": "SUCCESS",
        }
    except Exception as e:
        activity.logger.exception(f"Failed to inject inputs: {e}")
        _fail_run_at_setup(graph_execution_id, str(e))
        return {
            "graph_execution_id": graph_execution_id,
            "all_valid": False,
            "injected_count": 0,
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


def _resolve_sinks(
    output_sink_configs: list | None,
    node_sink_overrides: dict | None,
    node_id: str,
) -> list:
    """Merge all sink sources into one flat list for a given node.

    Args:
        output_sink_configs: Workflow-level sinks (primary + output_sinks from
            ExecuteGraphInput). Applied to every node.
        node_sink_overrides: Per-node runtime overrides keyed by node ID.
            Passed from ExecuteGraphInput.node_sink_overrides. We pick out
            only the sinks for *this* node_id.
        node_id: The current node's ID — used to look up its overrides.

    Returns:
        Flat list of sink config dicts (each has "name" and "config" keys).
    """
    resolved = list(output_sink_configs or [])
    resolved += (node_sink_overrides or {}).get(node_id, [])
    return resolved


def _resolve_graph_execution_id(
    graph_execution_id: UUID | str | None,
    metadata: dict | None,
) -> UUID | None:
    """Resolve graph_execution_id from explicit kwarg or metadata fallback."""
    candidate = graph_execution_id
    if candidate is None and isinstance(metadata, dict):
        candidate = metadata.get("graph_execution_id")
    if candidate is None:
        return None
    if isinstance(candidate, UUID):
        return candidate
    try:
        return UUID(str(candidate))
    except (ValueError, TypeError, AttributeError):
        return None


def _call_sinks_safe(
    resolved_sinks: list,
    node_id: str,
    node_name: str,
    template_name: str,
    inputs: dict,
    outputs: dict,
    status: str,
    graph_execution_id: UUID | str | None = None,
    metadata: dict | None = None,
    savepoint: bool = False,
) -> None:
    """Call output sinks if any are configured. Failures are logged, never raised.

    `savepoint` runs each sink in its own database savepoint; pass it when the
    caller holds a transaction (the node activity's final writes).

    Sinks get the run id as a typed field and as metadata["graph_execution_id"].
    Callers may pass graph_execution_id as a keyword argument or inside metadata.
    """
    if not resolved_sinks:
        return
    from agent_playground.services.engine.output_sink import call_sinks

    resolved_exec_id = _resolve_graph_execution_id(graph_execution_id, metadata)
    sink_metadata = dict(metadata or {})
    if resolved_exec_id is not None:
        sink_metadata["graph_execution_id"] = str(resolved_exec_id)

    call_sinks(
        sink_configs=resolved_sinks,
        context_kwargs={
            "node_id": node_id,
            "node_name": node_name,
            "template_name": template_name,
            "inputs": inputs,
            "outputs": outputs,
            "status": status,
            "metadata": sink_metadata,
            "graph_execution_id": resolved_exec_id,
        },
        savepoint=savepoint,
    )


INTERRUPTED_MESSAGE = (
    "The node was interrupted while it was running. Its call may have been sent "
    "once and was not sent again."
)
SECOND_LAUNCH_MESSAGE = (
    "The node was already running when this attempt started, so this is a second "
    "launch of it. It ran nothing and changed nothing."
)
SUPERSEDED_MESSAGE = (
    "Another attempt of this node holds it now; this attempt wrote nothing."
)


class _NodeInterrupted(Exception):
    """A retry found the node RUNNING and its runner cannot be repeated safely."""


class _ClaimLost(Exception):
    """This attempt no longer holds the node's row."""


def _superseded_result(node_id: str) -> dict:
    return {
        "node_id": node_id,
        "status": "FAILED",
        "outputs": {},
        "error": SUPERSEDED_MESSAGE,
    }


def _second_launch_result(node_id: str) -> dict:
    return {
        "node_id": node_id,
        "status": "FAILED",
        "outputs": {},
        "error": SECOND_LAUNCH_MESSAGE,
    }


def _recorded_result(row, node_id: str) -> dict:
    """What a node that is already SUCCESS, FAILED or SKIPPED recorded."""
    recorded: dict[str, Any] = {
        "node_id": node_id,
        "status": row.status.upper(),
        "outputs": {},
    }
    if row.error_message:
        recorded["error"] = row.error_message
    return recorded


def _lost_claim_result(graph_execution_id: str, node_id: str) -> dict:
    """The result of an attempt that lost its claim on the node's row.

    The attempt that took the row may already have finished the node.  Then its
    record is returned, as for any finished node: reporting this attempt as
    FAILED would fail a run whose node succeeded.  Otherwise another attempt
    still holds the row.
    """
    from agent_playground.models import NodeExecution
    from agent_playground.models.choices import NodeExecutionStatus

    row = NodeExecution.no_workspace_objects.filter(
        graph_execution_id=UUID(graph_execution_id), node_id=UUID(node_id)
    ).first()
    if row is not None and row.status in (
        NodeExecutionStatus.SUCCESS,
        NodeExecutionStatus.FAILED,
        NodeExecutionStatus.SKIPPED,
    ):
        return _recorded_result(row, node_id)
    return _superseded_result(node_id)


def _repeat_is_safe(runner, config: dict) -> bool:
    """Whether the runner says running the node again is safe (default: no).

    A runner whose answer raises fails the node: the caller is inside the node's
    own error handling, which records the failure and does not run the node.
    """
    return bool(runner.is_repeat_safe(config))


def _claim_node_execution(
    graph_execution_id: str, node_id: str, attempt: int
) -> tuple[Any, bool, dict | None]:
    """Take the node's row for this attempt.

    A RUNNING row does not say why it is RUNNING: the first attempt's worker may
    have died, the first attempt may still be alive (a thread cannot be
    stopped), or the workflow launched the node twice.  So:

    * a row already SUCCESS, FAILED or SKIPPED is returned as it was recorded;
    * attempt 1 that finds the row RUNNING is a second launch: it runs nothing
      and leaves the row alone;
    * otherwise the row is taken with one conditional update from the status and
      `started_at` this attempt saw to RUNNING with a new `started_at`.  If no
      row changes, another attempt has it.  `started_at` is the claim; every
      final write checks it (see _claim_held).

    Returns (row, row_was_running, result).  `result` is set when the attempt
    must return it without running the node.
    """
    from agent_playground.models import NodeExecution
    from agent_playground.models.choices import NodeExecutionStatus

    rows = NodeExecution.no_workspace_objects.filter(
        graph_execution_id=UUID(graph_execution_id), node_id=UUID(node_id)
    )
    row = rows.first()

    if row is None:
        try:
            with transaction.atomic():
                row = NodeExecution.no_workspace_objects.create(
                    graph_execution_id=UUID(graph_execution_id),
                    node_id=UUID(node_id),
                    status=NodeExecutionStatus.RUNNING,
                    started_at=timezone.now(),
                )
        except IntegrityError:
            # Another attempt wrote the row after this one read none.  A first
            # attempt that loses this is a second launch.  A retry reads the row
            # again and goes on as for any existing row: the other attempt may be
            # a stalled one that is about to be superseded, or one that finished.
            if attempt <= 1:
                return None, False, _second_launch_result(node_id)
            row = rows.first()
            if row is None:
                return None, False, _superseded_result(node_id)
        else:
            return row, False, None

    if row.status in (
        NodeExecutionStatus.SUCCESS,
        NodeExecutionStatus.FAILED,
        NodeExecutionStatus.SKIPPED,
    ):
        activity.logger.warning(
            f"Node {node_id} is already {row.status}; not running it again"
        )
        return None, False, _recorded_result(row, node_id)

    was_running = row.status == NodeExecutionStatus.RUNNING
    if was_running and attempt <= 1:
        activity.logger.warning(
            f"Node {node_id} is already RUNNING on its first attempt; "
            "this is a second launch and it is not run"
        )
        return None, False, _second_launch_result(node_id)

    claimed = _take_row(row)
    if claimed is None:
        return None, False, _lost_claim_result(graph_execution_id, node_id)
    return claimed, was_running, None


def _take_row(seen):
    """Claim the row `seen` with one conditional update; None if it changed.

    The update matches only while the row still has the status and `started_at`
    the attempt saw, so of two attempts that saw the same row only one takes it.
    The new `started_at` is the claim, so it must differ from the old one: with a
    clock that has not moved past it (same microsecond, or skew between workers)
    it is moved one microsecond past it.  It is kept here, not read back: a read
    after the update could return the claim of an attempt that took the row next.
    """
    from agent_playground.models import NodeExecution
    from agent_playground.models.choices import NodeExecutionStatus

    now = timezone.now()
    if seen.started_at is not None and now <= seen.started_at:
        now = seen.started_at + timedelta(microseconds=1)
    taken = NodeExecution.no_workspace_objects.filter(
        pk=seen.pk, status=seen.status, started_at=seen.started_at
    ).update(status=NodeExecutionStatus.RUNNING, started_at=now)
    if taken == 0:
        return None
    seen.status = NodeExecutionStatus.RUNNING
    seen.started_at = now
    return seen


@contextmanager
def _claim_held(pk, claimed_at):
    """Lock the node's row and yield it, only while it is still this attempt's.

    The row must be RUNNING with the `started_at` this attempt claimed it with.
    An attempt that has lost it raises _ClaimLost and has written nothing.
    """
    from agent_playground.models import NodeExecution
    from agent_playground.models.choices import NodeExecutionStatus

    with transaction.atomic():
        locked = NodeExecution.no_workspace_objects.select_for_update().get(pk=pk)
        if (
            locked.status != NodeExecutionStatus.RUNNING
            or locked.started_at != claimed_at
        ):
            raise _ClaimLost()
        yield locked


def _execute_node_sync(
    graph_execution_id: str,
    graph_version_id: str,
    node_id: str,
    output_sink_configs: list | None = None,
    node_sink_overrides: dict | None = None,
    topology_data: dict | None = None,
    attempt: int = 1,
) -> dict:
    """Synchronous implementation of execute_node.

    `attempt` is Temporal's attempt number for this activity (1 for the first).
    """
    close_old_connections()

    try:
        from agent_playground.models import GraphVersion
        from agent_playground.models.choices import NodeExecutionStatus
        from agent_playground.services.engine import (
            GraphTopology,
            collect_node_inputs,
            get_runner,
            route_node_outputs,
            store_node_inputs,
        )

        topology = GraphTopology.from_dict(topology_data)
        node = topology.get_node(UUID(node_id))

        # Build execution context with org/workspace for runners
        graph_version = GraphVersion.no_workspace_objects.select_related("graph").get(
            id=UUID(graph_version_id)
        )
        execution_context = {
            "organization_id": str(graph_version.graph.organization_id),
            "workspace_id": (
                str(graph_version.graph.workspace_id)
                if graph_version.graph.workspace_id
                else None
            ),
            "node_id": node_id,
        }

        # Take the node's row for this attempt (see _claim_node_execution): a
        # finished node is not run again, a node that is already RUNNING on the
        # first attempt is a second launch, and only one attempt can hold the row.
        node_execution, retried_running, early_result = _claim_node_execution(
            graph_execution_id, node_id, attempt
        )
        if early_result is not None:
            return early_result
        claimed_at = node_execution.started_at

        # Resolve template name and config early for sink calls
        template_name = node.node_template.name if node.node_template else ""
        config = node.config or {}
        resolved_sinks = _resolve_sinks(
            output_sink_configs,
            node_sink_overrides,
            node_id,
        )

        try:
            # Collect inputs
            inputs = collect_node_inputs(
                node_id=UUID(node_id),
                graph_execution_id=UUID(graph_execution_id),
                topology=topology,
            )

            # Store connected input data for observability & input-side validation
            store_node_inputs(
                node_id=UUID(node_id),
                node_execution=node_execution,
                topology=topology,
                inputs=inputs,
            )

            runner = get_runner(template_name)

            # A retry that finds the node RUNNING cannot tell whether the first
            # attempt's call was made.  Repeat it only when the runner says that
            # is safe; otherwise the node fails and nothing is sent again.
            if retried_running and not _repeat_is_safe(runner, config):
                raise _NodeInterrupted(INTERRUPTED_MESSAGE)

            # Execute node
            outputs = runner.run(config, inputs, execution_context)

            # Write the outputs, the sink calls and the final status under a lock
            # on the row, and only while this attempt still holds the claim.
            with _claim_held(node_execution.pk, claimed_at) as locked:
                # Route outputs (ExecutionData — graph-internal routing)
                routing_result = route_node_outputs(
                    node_id=UUID(node_id),
                    node_execution=locked,
                    topology=topology,
                    outputs=outputs,
                )

                # Call output sinks on SUCCESS
                _call_sinks_safe(
                    resolved_sinks,
                    node_id=node_id,
                    node_name=node.name,
                    template_name=template_name,
                    inputs=inputs,
                    outputs=outputs,
                    status="SUCCESS",
                    graph_execution_id=UUID(graph_execution_id),
                    savepoint=True,
                )

                # Mark as SUCCESS
                locked.status = NodeExecutionStatus.SUCCESS
                locked.completed_at = timezone.now()
                locked.save(update_fields=["status", "completed_at"])

            activity.logger.info(
                f"Node {node_id} completed successfully, "
                f"outputs_valid={routing_result.all_valid}"
            )

            return {
                "node_id": node_id,
                "status": "SUCCESS",
                "outputs": outputs,
            }

        except _ClaimLost:
            return _lost_claim_result(graph_execution_id, node_id)

        except Exception as e:
            try:
                with _claim_held(node_execution.pk, claimed_at) as locked:
                    # Call output sinks on FAILED so they can record the failure
                    _call_sinks_safe(
                        resolved_sinks,
                        node_id=node_id,
                        node_name=node.name,
                        template_name=template_name,
                        inputs=locals().get("inputs", {}),
                        outputs={},
                        status="FAILED",
                        graph_execution_id=UUID(graph_execution_id),
                        metadata={"error": str(e)},
                        savepoint=True,
                    )

                    # Mark as FAILED
                    locked.status = NodeExecutionStatus.FAILED
                    locked.completed_at = timezone.now()
                    locked.error_message = str(e)
                    locked.save(
                        update_fields=["status", "completed_at", "error_message"]
                    )
            except _ClaimLost:
                return _lost_claim_result(graph_execution_id, node_id)

            activity.logger.exception(f"Node {node_id} failed: {e}")
            return {
                "node_id": node_id,
                "status": "FAILED",
                "outputs": {},
                "error": str(e),
            }

    except Exception as e:
        activity.logger.exception(f"Failed to execute node {node_id}: {e}")
        # Leave the node FAILED, not PENDING.  Readiness reads the row, so a
        # node with no failed row would read as ready again and the nodes after
        # it would be skipped as a deadlock instead of for the failed upstream.
        _record_node_failed_before_run(graph_execution_id, node_id, str(e))
        return {
            "node_id": node_id,
            "status": "FAILED",
            "outputs": {},
            "error": str(e),
        }
    finally:
        close_old_connections()


def _record_node_failed_before_run(
    graph_execution_id: str, node_id: str, error: str
) -> None:
    """Best effort: mark a node FAILED when its activity failed before running it.

    Only a node still waiting to run is written: a PENDING row is moved to FAILED
    with one conditional update, and a node with no row gets one inserted.  A row
    another attempt holds or has finished keeps what that attempt wrote, even if
    it got there between the two steps (the insert then hits the unique
    constraint and is dropped).
    """
    try:
        from agent_playground.models import NodeExecution
        from agent_playground.models.choices import NodeExecutionStatus

        rows = NodeExecution.no_workspace_objects.filter(
            graph_execution_id=UUID(graph_execution_id), node_id=UUID(node_id)
        )
        failed = {
            "status": NodeExecutionStatus.FAILED,
            "completed_at": timezone.now(),
            "error_message": error,
        }
        if rows.filter(status=NodeExecutionStatus.PENDING).update(**failed):
            return
        try:
            with transaction.atomic():
                NodeExecution.no_workspace_objects.create(
                    graph_execution_id=UUID(graph_execution_id),
                    node_id=UUID(node_id),
                    **failed,
                )
        except IntegrityError:
            if rows.first() is None:
                raise
    except (DatabaseError, ValueError):
        # A database error, or an id that is not a UUID: the activity still
        # returns FAILED to the workflow; only the row is missing.
        activity.logger.exception(
            f"Could not record node {node_id} as failed (graph_execution_id={graph_execution_id})"
        )


def _get_ready_nodes_sync(
    graph_execution_id: str,
    graph_version_id: str,
    topology_data: dict | None = None,
) -> dict:
    """Synchronous implementation of get_ready_nodes."""
    close_old_connections()

    try:
        from agent_playground.services.engine import (
            GraphTopology,
            get_ready_and_skip_nodes,
        )
        from agent_playground.services.engine.branching import BRANCH_NOT_TAKEN_REASON

        topology = GraphTopology.from_dict(topology_data)

        ready_nodes, skip_nodes, pending_nodes = get_ready_and_skip_nodes(
            topology=topology,
            graph_execution_id=UUID(graph_execution_id),
        )

        return {
            "ready_node_ids": [str(nid) for nid in ready_nodes],
            "skip_nodes": [(str(nid), reason) for nid, reason in skip_nodes],
            "pending_node_ids": [str(nid) for nid in pending_nodes],
            "status": "SUCCESS",
            "branch_skip_node_ids": [
                str(nid)
                for nid, reason in skip_nodes
                if reason == BRANCH_NOT_TAKEN_REASON
            ],
        }
    except Exception as e:
        activity.logger.exception(f"Failed to get ready nodes: {e}")
        return {
            "ready_node_ids": [],
            "skip_nodes": [],
            "pending_node_ids": [],
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


def _mark_node_skipped_sync(
    graph_execution_id: str,
    node_id: str,
    reason: str,
    output_sink_configs: list | None = None,
    node_sink_overrides: dict | None = None,
) -> dict:
    """Synchronous implementation of mark_node_skipped."""
    close_old_connections()

    try:
        from agent_playground.services.engine import mark_node_skipped

        mark_node_skipped(
            node_id=UUID(node_id),
            graph_execution_id=UUID(graph_execution_id),
            reason=reason,
        )

        # Call sinks with SKIPPED status so cells get error state
        resolved_sinks = _resolve_sinks(
            output_sink_configs, node_sink_overrides, node_id
        )
        _call_sinks_safe(
            resolved_sinks,
            node_id=node_id,
            node_name="",
            template_name="",
            inputs={},
            outputs={},
            status="SKIPPED",
            graph_execution_id=UUID(graph_execution_id),
            metadata={"error": reason},
        )

        return {
            "node_id": node_id,
            "status": "SUCCESS",
        }
    except Exception as e:
        activity.logger.exception(f"Failed to mark node {node_id} as skipped: {e}")
        return {
            "node_id": node_id,
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


def _collect_outputs_sync(
    graph_execution_id: str,
    graph_version_id: str,
    topology_data: dict | None = None,
) -> dict:
    """Synchronous implementation of collect_outputs."""
    close_old_connections()

    try:
        from agent_playground.services.engine import (
            GraphTopology,
            collect_graph_outputs,
        )

        topology = GraphTopology.from_dict(topology_data)

        outputs = collect_graph_outputs(
            graph_execution_id=UUID(graph_execution_id),
            topology=topology,
        )

        return {
            "graph_execution_id": graph_execution_id,
            "output_payload": outputs,
            "status": "SUCCESS",
        }
    except Exception as e:
        activity.logger.exception(f"Failed to collect outputs: {e}")
        return {
            "graph_execution_id": graph_execution_id,
            "output_payload": {},
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


# =============================================================================
# Activity Definitions
# =============================================================================


@activity.defn
async def analyze_graph_activity(input: AnalyzeGraphInput) -> AnalyzeGraphOutput:
    """Analyze a graph version and build its topology."""
    result = await otel_sync_to_async(_analyze_graph_sync, thread_sensitive=False)(
        input.graph_version_id, input.graph_execution_id
    )
    return AnalyzeGraphOutput(**result)


@activity.defn
async def inject_inputs_activity(input: InjectInputsInput) -> InjectInputsOutput:
    """Inject input data into the graph's unconnected input ports."""
    result = await otel_sync_to_async(_inject_inputs_sync, thread_sensitive=False)(
        input.graph_execution_id,
        input.graph_version_id,
        input.input_payload,
        input.topology_data,
    )
    return InjectInputsOutput(**result)


@activity.defn
async def execute_node_activity(input: ExecuteNodeInput) -> ExecuteNodeOutput:
    """Execute a single node (atomic or module)."""
    attempt = activity.info().attempt
    async with Heartbeater():
        result = await otel_sync_to_async(_execute_node_sync, thread_sensitive=False)(
            input.graph_execution_id,
            input.graph_version_id,
            input.node_id,
            input.output_sink_configs,
            input.node_sink_overrides,
            input.topology_data,
            attempt,
        )
    return ExecuteNodeOutput(**result)


@activity.defn
async def get_ready_nodes_activity(input: GetReadyNodesInput) -> GetReadyNodesOutput:
    """Get nodes that are ready to execute and nodes that should be skipped."""
    result = await otel_sync_to_async(_get_ready_nodes_sync, thread_sensitive=False)(
        input.graph_execution_id,
        input.graph_version_id,
        input.topology_data,
    )
    return GetReadyNodesOutput(**result)


@activity.defn
async def mark_node_skipped_activity(
    input: MarkNodeSkippedInput,
) -> MarkNodeSkippedOutput:
    """Mark a node as skipped due to upstream failure."""
    if input.error:
        activity.logger.exception(
            "Graph execution error: node %s skipped (graph_execution_id=%s, reason=%s)",
            input.node_id,
            input.graph_execution_id,
            input.reason,
        )
    result = await otel_sync_to_async(_mark_node_skipped_sync, thread_sensitive=False)(
        input.graph_execution_id,
        input.node_id,
        input.reason,
        input.output_sink_configs,
        input.node_sink_overrides,
    )
    return MarkNodeSkippedOutput(**result)


@activity.defn
async def collect_outputs_activity(input: CollectOutputsInput) -> CollectOutputsOutput:
    """Collect final outputs from the graph's unconnected output ports."""
    result = await otel_sync_to_async(_collect_outputs_sync, thread_sensitive=False)(
        input.graph_execution_id,
        input.graph_version_id,
        input.topology_data,
    )
    return CollectOutputsOutput(**result)


# =============================================================================
# Graph Execution Finalization
# =============================================================================


def _finalize_graph_execution_sync(
    graph_execution_id: str,
    status: str,
    output_payload: dict,
    error: str | None,
) -> dict:
    """Update the GraphExecution DB record with final status and outputs."""
    close_old_connections()

    try:
        from agent_playground.models import GraphExecution
        from agent_playground.models.choices import GraphExecutionStatus

        graph_execution = GraphExecution.no_workspace_objects.get(
            id=UUID(graph_execution_id)
        )

        graph_execution.status = (
            GraphExecutionStatus.SUCCESS
            if status == "SUCCESS"
            else GraphExecutionStatus.FAILED
        )
        graph_execution.output_payload = output_payload
        graph_execution.completed_at = timezone.now()
        if error:
            graph_execution.error_message = error
        graph_execution.save(
            update_fields=["status", "output_payload", "completed_at", "error_message"]
        )

        return {
            "graph_execution_id": graph_execution_id,
            "status": "SUCCESS",
        }
    except Exception as e:
        activity.logger.exception(f"Failed to finalize graph execution: {e}")
        return {
            "graph_execution_id": graph_execution_id,
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


@activity.defn
async def finalize_graph_execution_activity(
    input: FinalizeGraphExecutionInput,
) -> FinalizeGraphExecutionOutput:
    """Update GraphExecution DB record with final status and outputs."""
    result = await otel_sync_to_async(
        _finalize_graph_execution_sync, thread_sensitive=False
    )(
        input.graph_execution_id,
        input.status,
        input.output_payload,
        input.error,
    )
    return FinalizeGraphExecutionOutput(**result)


# =============================================================================
# Module Execution Activities
# =============================================================================


def _module_link_allowed(
    parent_graph_execution_id: str, parent_graph_version_id: str, module_node
) -> bool:
    """
    Return whether a parent run may start the version ``module_node`` links.

    The parent run must still exist and run the version holding
    ``module_node``, and its graph must be allowed to run the linked version
    and every link nested inside it (see ``can_reference_graph_version``). A
    missing or deleted linked version is never allowed. Everything is read
    from the primary.
    """
    from agent_playground.models import GraphExecution
    from agent_playground.utils.graph_validation import can_reference_graph_version
    from tfc.routers import force_primary

    with force_primary():
        parent = (
            GraphExecution.no_workspace_objects.using("default")
            .select_related("graph_version__graph")
            .filter(id=UUID(parent_graph_execution_id))
            .first()
        )
        if parent is None:
            return False
        if parent.graph_version_id != UUID(parent_graph_version_id):
            return False
        if module_node.graph_version_id != parent.graph_version_id:
            return False
        owner_graph = parent.graph_version.graph
        ref_version = module_node.ref_graph_version
        return can_reference_graph_version(owner_graph, ref_version)


MODULE_RETRY_VERSION_MESSAGE = (
    "The module node's child run, made by an earlier attempt, is of another "
    "version than the one this run names. It was not started."
)


def _existing_child_run(parent_graph_execution_id: str, module_node_id: str):
    """The child run an earlier setup attempt made for this module node run."""
    from agent_playground.models import GraphExecution

    return (
        GraphExecution.no_workspace_objects.using("default")
        .filter(
            parent_node_execution__graph_execution_id=UUID(parent_graph_execution_id),
            parent_node_execution__node_id=UUID(module_node_id),
        )
        .order_by("created_at")
        .first()
    )


def _fail_module_node_on_retry(
    parent_graph_execution_id: str, module_node_id: str, message: str
) -> dict:
    """Fail a module node run whose retry cannot go on; the child run is untouched."""
    from agent_playground.models import NodeExecution
    from agent_playground.models.choices import NodeExecutionStatus

    NodeExecution.no_workspace_objects.filter(
        graph_execution_id=UUID(parent_graph_execution_id),
        node_id=UUID(module_node_id),
        status=NodeExecutionStatus.RUNNING,
    ).update(
        status=NodeExecutionStatus.FAILED,
        completed_at=timezone.now(),
        error_message=message,
    )
    return {
        "child_graph_execution_id": "",
        "child_graph_version_id": "",
        "module_node_id": module_node_id,
        "status": "FAILED",
        "error": message,
    }


def _module_refusal(module_node_id: str) -> dict:
    """The result of a module setup step whose link was refused."""
    from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE

    return {
        "child_graph_execution_id": "",
        "child_graph_version_id": "",
        "module_node_id": module_node_id,
        "status": "FAILED",
        "error": REFERENCE_NOT_FOUND_MESSAGE,
    }


def _refuse_module_node(parent_graph_execution_id: str, module_node_id: str) -> dict:
    """
    Mark a module node run whose link may not be used as FAILED with the
    fixed message. No child run is created and no input is stored. Returns
    the result of the module setup step.
    """
    from agent_playground.models import Graph, GraphExecution, NodeExecution
    from agent_playground.models.choices import NodeExecutionStatus
    from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE

    with transaction.atomic():
        parent_graph_id = (
            GraphExecution.no_workspace_objects.using("default")
            .filter(id=UUID(parent_graph_execution_id))
            .values_list("graph_version__graph_id", flat=True)
            .first()
        )
        if parent_graph_id is not None:
            Graph.no_workspace_objects.using("default").select_for_update(
                of=("self",)
            ).filter(pk=parent_graph_id).exists()
        parent_live = (
            GraphExecution.no_workspace_objects.using("default")
            .filter(
                id=UUID(parent_graph_execution_id),
                deleted=False,
                graph_version__deleted=False,
                graph_version__graph__deleted=False,
            )
            .exists()
        )
        now = timezone.now()
        if parent_live:
            NodeExecution.no_workspace_objects.update_or_create(
                graph_execution_id=UUID(parent_graph_execution_id),
                node_id=UUID(module_node_id),
                defaults={
                    "status": NodeExecutionStatus.FAILED,
                    "completed_at": now,
                    "error_message": REFERENCE_NOT_FOUND_MESSAGE,
                },
            )
        else:
            # Mark any pre-existing NodeExecution FAILED and soft-deleted without
            # creating a new live row on an already-deleted parent execution.
            NodeExecution.all_objects.using("default").filter(
                graph_execution_id=UUID(parent_graph_execution_id),
                node_id=UUID(module_node_id),
            ).update(
                status=NodeExecutionStatus.FAILED,
                completed_at=now,
                error_message=REFERENCE_NOT_FOUND_MESSAGE,
                deleted=True,
                deleted_at=now,
            )
    activity.logger.warning(f"Module link refused: module_node={module_node_id}")
    return _module_refusal(module_node_id)


def _setup_module_execution_sync(
    parent_graph_execution_id: str,
    parent_graph_version_id: str,
    module_node_id: str,
    topology_data: dict | None = None,
) -> dict:
    """
    Set up a module node execution by creating child GraphExecution and injecting inputs.

    The module node's link is checked again first (see
    ``_module_link_allowed``); a link that may not be used fails the module
    node run with the fixed message, before any child run or input exists.
    A module node refused that way is never started later, by a retry, even
    when its link can be used again by then.
    """
    close_old_connections()

    try:
        from agent_playground.models import Graph, GraphVersion, NodeExecution
        from agent_playground.models.choices import NodeExecutionStatus
        from agent_playground.services.engine import (
            GraphTopology,
            collect_node_inputs,
            store_node_inputs,
        )
        from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE
        from tfc.routers import force_primary
        from tfc.temporal.agent_playground.client import _create_graph_execution

        refused = NodeExecution.no_workspace_objects.using("default").filter(
            graph_execution_id=UUID(parent_graph_execution_id),
            node_id=UUID(module_node_id),
            status=NodeExecutionStatus.FAILED,
            error_message=REFERENCE_NOT_FOUND_MESSAGE,
        )
        if refused.exists():
            return _module_refusal(module_node_id)

        # Get parent topology and module node; the module node's link is read
        # from the primary, as it is checked below.
        with force_primary():
            parent_topology = GraphTopology.from_dict(topology_data)
        module_node = parent_topology.get_node(UUID(module_node_id))

        # Get child graph version ID
        child_graph_version_id = parent_topology.get_module_child_graph_version_id(
            UUID(module_node_id)
        )

        # Links may change after the parent run started.
        if not _module_link_allowed(
            parent_graph_execution_id, parent_graph_version_id, module_node
        ):
            return _refuse_module_node(parent_graph_execution_id, module_node_id)

        # Collect module node inputs from the parent graph before opening the
        # write transaction so reads never hold graph locks.
        module_inputs = collect_node_inputs(
            node_id=UUID(module_node_id),
            graph_execution_id=UUID(parent_graph_execution_id),
            topology=parent_topology,
        )

        # Remap module input keys to child graph port routing_keys using ref_port.
        # Module ports use display_name as routing_key (key="custom"), but child
        # graph ports may use a different routing_key. ref_port links them directly.
        child_input_payload: dict = {}
        module_input_ports = parent_topology.node_input_ports.get(
            UUID(module_node_id), []
        )
        for port in module_input_ports:
            if port.routing_key in module_inputs and port.ref_port_id:
                ref_port = parent_topology.ports.get(port.ref_port_id)
                if ref_port is None:
                    # ref_port is in child graph, not parent topology — fetch it
                    from agent_playground.models import Port as PortModel

                    try:
                        ref_port = PortModel.no_workspace_objects.get(
                            id=port.ref_port_id
                        )
                    except PortModel.DoesNotExist:
                        continue
                child_input_payload[ref_port.routing_key] = module_inputs[
                    port.routing_key
                ]
            elif port.routing_key in module_inputs:
                # No ref_port — fall back to same key (backward compatibility)
                child_input_payload[port.routing_key] = module_inputs[port.routing_key]

        # Lock the parent and child graphs in canonical PK order, verify the parent
        # execution is still live, and persist RUNNING NodeExecution + child
        # GraphExecution + input data atomically so concurrent deletion or link
        # refusal rolls back cleanly without leaving stray rows.
        from agent_playground.models import GraphExecution
        from agent_playground.utils.reference_locks import lock_reference_graphs

        try:
            with transaction.atomic():
                parent_execution = (
                    GraphExecution.no_workspace_objects.using("default")
                    .select_related("graph_version__graph")
                    .filter(
                        id=UUID(parent_graph_execution_id),
                        deleted=False,
                        graph_version__deleted=False,
                        graph_version__graph__deleted=False,
                    )
                    .first()
                )
                if parent_execution is None:
                    return _module_refusal(module_node_id)

                lock_reference_graphs(
                    parent_execution.graph_version.graph,
                    [parent_execution.graph_version_id, child_graph_version_id],
                )
                parent_live = (
                    GraphExecution.no_workspace_objects.using("default")
                    .filter(
                        id=UUID(parent_graph_execution_id),
                        deleted=False,
                        graph_version__deleted=False,
                        graph_version__graph__deleted=False,
                    )
                    .exists()
                )
                if not parent_live:
                    return _module_refusal(module_node_id)

                if not _module_link_allowed(
                    parent_graph_execution_id, parent_graph_version_id, module_node
                ):
                    raise ValueError(REFERENCE_NOT_FOUND_MESSAGE)

                # A retry finds the child run the first attempt made (it commits
                # with the module node's row and the inputs, so one exists only if
                # they do) and returns it as it is.  A second child run would
                # leave the first one with nobody to start it, and a child run
                # already started must not be started or reset.
                existing = _existing_child_run(
                    parent_graph_execution_id, module_node_id
                )
                if existing is not None:
                    if existing.graph_version_id != child_graph_version_id:
                        return _fail_module_node_on_retry(
                            parent_graph_execution_id,
                            module_node_id,
                            MODULE_RETRY_VERSION_MESSAGE,
                        )
                    return {
                        "child_graph_execution_id": str(existing.id),
                        "child_graph_version_id": str(existing.graph_version_id),
                        "module_node_id": module_node_id,
                        "input_payload": module_inputs,
                        "status": "SUCCESS",
                    }

                parent_node_execution, _ = (
                    NodeExecution.no_workspace_objects.update_or_create(
                        graph_execution_id=UUID(parent_graph_execution_id),
                        node_id=UUID(module_node_id),
                        defaults={
                            "status": NodeExecutionStatus.RUNNING,
                            "started_at": timezone.now(),
                        },
                    )
                )
                child_execution_id = _create_graph_execution(
                    child_graph_version_id,
                    child_input_payload,
                    parent_node_execution=parent_node_execution,
                )
                store_node_inputs(
                    node_id=UUID(module_node_id),
                    node_execution=parent_node_execution,
                    topology=parent_topology,
                    inputs=module_inputs,
                )
        except (
            ValueError,
            ValidationError,
            Graph.DoesNotExist,
            GraphVersion.DoesNotExist,
            NodeExecution.DoesNotExist,
        ):
            # The link or parent execution changed while the child run was being created.
            return _refuse_module_node(parent_graph_execution_id, module_node_id)

        activity.logger.info(
            f"Setup module execution: module_node={module_node_id}, "
            f"child_graph_execution={child_execution_id}, "
            f"input_keys={list(module_inputs.keys())}"
        )

        return {
            "child_graph_execution_id": child_execution_id,
            "child_graph_version_id": str(child_graph_version_id),
            "module_node_id": module_node_id,
            "input_payload": module_inputs,
            "status": "SUCCESS",
        }

    except Exception as e:
        activity.logger.exception(f"Failed to setup module execution: {e}")
        return {
            "child_graph_execution_id": "",
            "child_graph_version_id": "",
            "module_node_id": module_node_id,
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


def _finalize_module_execution_sync(
    parent_graph_execution_id: str,
    parent_graph_version_id: str,
    child_graph_execution_id: str,
    child_graph_version_id: str,
    module_node_id: str,
    child_status: str,
    topology_data: dict | None = None,
    output_sink_configs: list | None = None,
    node_sink_overrides: dict | None = None,
) -> dict:
    """
    Finalize a module node execution by routing child outputs to module node.
    """
    close_old_connections()

    try:
        from agent_playground.models import GraphExecution, NodeExecution
        from agent_playground.models.choices import (
            GraphExecutionStatus,
            NodeExecutionStatus,
        )
        from agent_playground.services.engine import (
            GraphAnalyzer,
            GraphTopology,
            route_module_outputs,
        )
        from agent_playground.utils.graph_validation import REFERENCE_NOT_FOUND_MESSAGE

        # Get node execution
        node_execution = NodeExecution.no_workspace_objects.get(
            graph_execution_id=UUID(parent_graph_execution_id),
            node_id=UUID(module_node_id),
        )

        if child_status != "SUCCESS":
            child_error = f"Child graph execution failed: {child_status}"
            if node_execution.error_message == REFERENCE_NOT_FOUND_MESSAGE:
                # The child run was refused before start and left the fixed
                # message on this node run; keep it.
                child_error = REFERENCE_NOT_FOUND_MESSAGE
            # Child workflow failed - mark module node as failed
            node_execution.status = NodeExecutionStatus.FAILED
            node_execution.completed_at = timezone.now()
            node_execution.error_message = child_error
            node_execution.save(
                update_fields=["status", "completed_at", "error_message"]
            )

            # Call sinks so cell shows error state
            resolved_sinks = _resolve_sinks(
                output_sink_configs, node_sink_overrides, module_node_id
            )
            _call_sinks_safe(
                resolved_sinks,
                node_id=module_node_id,
                node_name="",
                template_name="",
                inputs={},
                outputs={},
                status="FAILED",
                graph_execution_id=UUID(parent_graph_execution_id),
                metadata={"error": child_error},
            )

            return {
                "module_node_id": module_node_id,
                "status": "FAILED",
                "error": child_error,
            }

        # Route child outputs to module node
        parent_topology = GraphTopology.from_dict(topology_data)
        child_topology = GraphAnalyzer.analyze(UUID(child_graph_version_id))

        routing_result = route_module_outputs(
            parent_graph_execution_id=UUID(parent_graph_execution_id),
            child_graph_execution_id=UUID(child_graph_execution_id),
            module_node_id=UUID(module_node_id),
            parent_topology=parent_topology,
            child_topology=child_topology,
        )

        # Mark module node as SUCCESS
        node_execution.status = NodeExecutionStatus.SUCCESS
        node_execution.completed_at = timezone.now()
        node_execution.save(update_fields=["status", "completed_at"])

        # Collect routed outputs for the sink call
        from agent_playground.models import ExecutionData

        module_outputs = {}
        for ed in ExecutionData.no_workspace_objects.filter(
            node_execution=node_execution,
            port__direction="output",
        ).select_related("port"):
            if ed.is_valid:
                module_outputs[ed.port.routing_key] = ed.payload

        # Call sinks so cell shows the module output
        resolved_sinks = _resolve_sinks(
            output_sink_configs, node_sink_overrides, module_node_id
        )
        _call_sinks_safe(
            resolved_sinks,
            node_id=module_node_id,
            node_name="",
            template_name="",
            inputs={},
            outputs=module_outputs,
            status="SUCCESS",
            graph_execution_id=UUID(parent_graph_execution_id),
        )

        activity.logger.info(
            f"Finalized module execution: module_node={module_node_id}, "
            f"outputs_valid={routing_result.all_valid}"
        )

        return {
            "module_node_id": module_node_id,
            "status": "SUCCESS",
        }

    except Exception as e:
        activity.logger.exception(f"Failed to finalize module execution: {e}")

        # Try to mark node as failed
        try:
            from agent_playground.models import NodeExecution
            from agent_playground.models.choices import NodeExecutionStatus

            node_execution = NodeExecution.no_workspace_objects.get(
                graph_execution_id=UUID(parent_graph_execution_id),
                node_id=UUID(module_node_id),
            )
            node_execution.status = NodeExecutionStatus.FAILED
            node_execution.completed_at = timezone.now()
            node_execution.error_message = str(e)
            node_execution.save(
                update_fields=["status", "completed_at", "error_message"]
            )
        except Exception:
            pass

        # Best-effort sink call for error state
        try:
            resolved_sinks = _resolve_sinks(
                output_sink_configs, node_sink_overrides, module_node_id
            )
            _call_sinks_safe(
                resolved_sinks,
                node_id=module_node_id,
                node_name="",
                template_name="",
                inputs={},
                outputs={},
                status="FAILED",
                graph_execution_id=UUID(parent_graph_execution_id),
                metadata={"error": str(e)},
            )
        except Exception:
            pass

        return {
            "module_node_id": module_node_id,
            "status": "FAILED",
            "error": str(e),
        }
    finally:
        close_old_connections()


@activity.defn
async def setup_module_execution_activity(
    input: SetupModuleExecutionInput,
) -> SetupModuleExecutionOutput:
    """Set up a module node execution by creating child GraphExecution."""
    result = await otel_sync_to_async(
        _setup_module_execution_sync, thread_sensitive=False
    )(
        input.parent_graph_execution_id,
        input.parent_graph_version_id,
        input.module_node_id,
        input.topology_data,
    )
    return SetupModuleExecutionOutput(**result)


@activity.defn
async def finalize_module_execution_activity(
    input: FinalizeModuleExecutionInput,
) -> FinalizeModuleExecutionOutput:
    """Finalize a module node execution by routing child outputs."""
    result = await otel_sync_to_async(
        _finalize_module_execution_sync, thread_sensitive=False
    )(
        input.parent_graph_execution_id,
        input.parent_graph_version_id,
        input.child_graph_execution_id,
        input.child_graph_version_id,
        input.module_node_id,
        input.child_status,
        input.topology_data,
        input.output_sink_configs,
        input.node_sink_overrides,
    )
    return FinalizeModuleExecutionOutput(**result)


# =============================================================================
# Standalone Node Execution (no graph context)
# =============================================================================


def _execute_node_standalone_sync(
    template_name: str,
    config: dict,
    inputs: dict,
    organization_id: str,
    output_sink_configs: list | None = None,
    node_id: str = "",
    node_name: str = "",
    workspace_id: str = "",
    metadata: dict | None = None,
) -> dict:
    """Execute a node runner standalone — no GraphExecution or ExecutionData.

    Used by other Temporal workflows that want to run a node runner and store
    outputs via sinks without the full graph execution machinery.
    """
    close_old_connections()

    outputs = {}
    status = "SUCCESS"
    error = None
    sink_results = []

    try:
        from agent_playground.services.engine import get_runner

        execution_context = {
            "organization_id": organization_id,
            "workspace_id": workspace_id or None,
            "node_id": node_id,
        }
        runner = get_runner(template_name)
        outputs = runner.run(config, inputs, execution_context)

    except Exception as e:
        status = "FAILED"
        error = str(e)
        activity.logger.exception(f"Standalone node execution failed: {e}")

    # Always call sinks (even on failure so they can record it)
    if output_sink_configs:
        from agent_playground.services.engine.output_sink import call_sinks

        sink_results = call_sinks(
            sink_configs=output_sink_configs,
            context_kwargs={
                "node_id": node_id,
                "node_name": node_name,
                "template_name": template_name,
                "inputs": inputs,
                "outputs": outputs,
                "status": status,
                "metadata": metadata or {},
            },
        )

    close_old_connections()

    return {
        "status": status,
        "outputs": outputs,
        "error": error,
        "sink_results": sink_results,
    }


@activity.defn
async def execute_node_standalone_activity(
    input: ExecuteNodeStandaloneInput,
) -> ExecuteNodeStandaloneOutput:
    """Execute a node runner standalone — no graph context, outputs go to sinks."""
    async with Heartbeater():
        result = await otel_sync_to_async(
            _execute_node_standalone_sync, thread_sensitive=False
        )(
            input.template_name,
            input.config,
            input.inputs,
            input.organization_id,
            input.output_sink_configs,
            input.node_id,
            input.node_name,
            input.workspace_id,
            input.metadata,
        )
    return ExecuteNodeStandaloneOutput(**result)


# All activities for registration
ALL_ACTIVITIES = [
    analyze_graph_activity,
    inject_inputs_activity,
    execute_node_activity,
    get_ready_nodes_activity,
    mark_node_skipped_activity,
    collect_outputs_activity,
    finalize_graph_execution_activity,
    setup_module_execution_activity,
    finalize_module_execution_activity,
    execute_node_standalone_activity,
]


__all__ = [
    "analyze_graph_activity",
    "inject_inputs_activity",
    "execute_node_activity",
    "get_ready_nodes_activity",
    "mark_node_skipped_activity",
    "collect_outputs_activity",
    "finalize_graph_execution_activity",
    "setup_module_execution_activity",
    "finalize_module_execution_activity",
    "execute_node_standalone_activity",
    "ALL_ACTIVITIES",
]
