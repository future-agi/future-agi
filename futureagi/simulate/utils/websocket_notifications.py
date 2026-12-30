import json
import threading
from collections.abc import Sequence
from enum import StrEnum
from functools import partial
from typing import Any

import redis
import structlog
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.db import transaction

from simulate.selectors.agent_environments import environment_agent_id
from sockets.org_scope import (
    environment_updates_group,
    epoch_updates_environment_group,
    epoch_updates_group,
)

logger = structlog.get_logger(__name__)

_redis_client = None
_redis_lock = threading.Lock()
_EPOCH_QUEUE_DEBOUNCE_SECONDS = 3
_REDIS_CONNECT_TIMEOUT_SECONDS = 1.0
_REDIS_SOCKET_TIMEOUT_SECONDS = 1.0


def _get_redis():
    global _redis_client
    if _redis_client is None:
        with _redis_lock:
            if _redis_client is None:
                _redis_client = redis.from_url(
                    settings.REDIS_URL,
                    socket_connect_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS,
                    socket_timeout=_REDIS_SOCKET_TIMEOUT_SECONDS,
                    retry_on_timeout=False,
                )
    return _redis_client


class EnvironmentUpdateResource(StrEnum):
    HARNESS_JOB = "harness_job"
    CONVERSATION = "conversation"
    SIMULATION_RUN = "simulation_run"
    SOURCE_REVIEW = "source_review"
    SOURCE_GENERATION = "source_generation"
    VERSIONING = "versioning"
    EVIDENCE_IMPORT = "evidence_import"
    BENCHMARK_IMPORT = "benchmark_import"
    RELEASE_FIT = "release_fit"
    RUN_ASK = "run_ask"
    DEBUG_ANALYSIS = "debug_analysis"


_AGENT_SCOPED_RESOURCES = frozenset(
    {
        EnvironmentUpdateResource.HARNESS_JOB,
        EnvironmentUpdateResource.SOURCE_REVIEW,
        EnvironmentUpdateResource.VERSIONING,
        EnvironmentUpdateResource.BENCHMARK_IMPORT,
    }
)


def _names_an_agent(resource: str, environment_id: Any, job_id: Any) -> bool:
    if environment_id is None or resource not in _AGENT_SCOPED_RESOURCES:
        return False
    return job_id is None or str(job_id) == str(environment_id)


def _environment_agent_id(environment_id: Any) -> Any:
    """The agent an environment tests, or ``None`` when it has none or cannot be read."""
    try:
        return environment_agent_id(environment_id)
    except Exception:
        logger.warning(
            "environment_ws_agent_lookup_failed",
            environment_id=str(environment_id),
            exc_info=True,
        )
        return None


def notify_simulation_update(
    organization_id,
    run_test_id,
    test_execution_id=None,
    *,
    workspace_id=None,
    call_execution_id=None,
    status=None,
    publish_environment: bool = False,
):
    """
    Publish a simulation update notification via Redis pub/sub.

    The SimulationUpdateConsumer subscribes to the organization-scoped channel
    and forwards the message to the connected frontend client over WebSocket.
    When ``publish_environment`` is True, also publishes an org/workspace-scoped
    Channels ``environment_update`` event for Environment run views.
    """
    channel = f"simulation_updates:{organization_id}:{run_test_id}"
    message = json.dumps(
        {
            "type": "simulation_update",
            "data": {
                "run_test_id": str(run_test_id),
                "test_execution_id": (
                    str(test_execution_id) if test_execution_id else None
                ),
            },
        }
    )
    try:
        _get_redis().publish(channel, message)
        logger.info(
            "simulation_update_published",
            run_test_id=str(run_test_id),
            test_execution_id=str(test_execution_id) if test_execution_id else None,
        )
    except Exception:
        logger.exception(
            "Failed to publish simulation_update to Redis",
            run_test_id=str(run_test_id),
        )
    if publish_environment:
        notify_environment_update(
            organization_id=organization_id,
            workspace_id=workspace_id,
            resource=EnvironmentUpdateResource.SIMULATION_RUN,
            run_test_id=run_test_id,
            test_execution_id=test_execution_id,
            call_execution_id=call_execution_id,
            state=status,
        )


def _send_epoch_group_event(
    organization_id: Any,
    *,
    event_type: str,
    payload: dict[str, Any],
    environment_id: Any = None,
    environment_ids: Sequence[Any] = (),
    **log_context: str,
) -> None:
    """Publish an Epoch notification to environment-scoped and org Channels groups; fail open."""
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        target_groups: list[str] = []
        if environment_id is not None and str(environment_id):
            target_groups.append(
                epoch_updates_environment_group(organization_id, environment_id)
            )
        for env_id in environment_ids:
            if env_id is not None and str(env_id):
                group = epoch_updates_environment_group(organization_id, env_id)
                if group not in target_groups:
                    target_groups.append(group)
        org_group = epoch_updates_group(organization_id)
        if org_group not in target_groups:
            target_groups.append(org_group)
        send = async_to_sync(layer.group_send)
        message = {"type": event_type, "payload": payload}
        for group in target_groups:
            send(group, message)
    except Exception:
        logger.exception(
            "epoch_ws_notify_failed",
            event_type=event_type,
            organization_id=str(organization_id),
            **log_context,
        )


def notify_epoch_update(
    *,
    fix_run_id: Any,
    organization_id: Any,
    environment_id: Any,
    workspace_id: Any = None,
    event: str,
    state: str,
    stage: str = "",
    step: str = "",
    queue: dict[str, Any] | None = None,
    eval_grading: str | None = None,
) -> None:
    """Push an Epoch state/stage/grading transition to connected org tabs."""
    payload = {
        "type": "epoch_update",
        "data": {
            "event": event,
            "fix_run_id": str(fix_run_id),
            "environment_id": str(environment_id),
            "workspace_id": str(workspace_id) if workspace_id else None,
            "state": state,
            "stage": stage,
            "step": step,
            "queue": queue,
            "eval_grading": eval_grading,
        },
    }
    _send_epoch_group_event(
        organization_id,
        event_type="epoch_update",
        payload=payload,
        environment_id=environment_id,
        fix_run_id=str(fix_run_id),
        fix_event=event,
    )


def acquire_epoch_queue_debounce(organization_id: Any) -> bool:
    """Claim the per-org queue-change debounce slot; fail open on Redis errors."""
    debounce_key = f"ws:epoch_q:{organization_id}"
    try:
        return bool(
            _get_redis().set(
                debounce_key,
                "1",
                nx=True,
                ex=_EPOCH_QUEUE_DEBOUNCE_SECONDS,
            )
        )
    except Exception:
        logger.warning(
            "epoch_queue_debounce_failed",
            organization_id=str(organization_id),
            exc_info=True,
        )
        return True


def notify_epoch_queue_changed(
    *,
    organization_id: Any,
    workspace_id: Any = None,
    affected_fix_run_ids: Sequence[Any] = (),
    environment_ids: Sequence[Any] = (),
    debounce: bool = True,
) -> None:
    """Push a debounced (<=1 per 3s per org) queue-rank shift notice to org tabs."""
    if debounce and not acquire_epoch_queue_debounce(organization_id):
        return
    ids = list(
        dict.fromkeys(str(one) for one in affected_fix_run_ids if one is not None)
    )
    if not ids:
        return
    payload = {
        "type": "epoch_queue_changed",
        "data": {
            "workspace_id": str(workspace_id) if workspace_id else None,
            "affected_fix_run_ids": ids,
        },
    }
    _send_epoch_group_event(
        organization_id,
        event_type="epoch_queue_changed",
        payload=payload,
        environment_ids=environment_ids,
    )


def notify_issue_epoch_update(
    *,
    job_id: Any,
    organization_id: Any,
    environment_id: Any,
    workspace_id: Any = None,
    fix_run_id: Any = None,
) -> None:
    """Push an Error Feed issue-to-Epoch lifecycle update to connected org tabs."""
    payload = {
        "type": "issue_epoch_update",
        "data": {
            "job_id": str(job_id),
            "environment_id": str(environment_id),
            "workspace_id": str(workspace_id) if workspace_id else None,
            "fix_run_id": str(fix_run_id) if fix_run_id else None,
        },
    }
    _send_epoch_group_event(
        organization_id,
        event_type="issue_epoch_update",
        payload=payload,
        environment_id=environment_id,
        job_id=str(job_id),
    )


def schedule_epoch_update(
    fix_run: Any,
    *,
    event: str,
    queue: dict[str, Any] | None = None,
    eval_grading: str | None = None,
) -> None:
    """Snapshot ``fix_run`` state now and publish an ``epoch_update`` after commit."""
    callback = partial(
        notify_epoch_update,
        fix_run_id=str(fix_run.id),
        organization_id=str(fix_run.organization_id),
        environment_id=str(fix_run.environment_id),
        workspace_id=str(fix_run.workspace_id) if fix_run.workspace_id else None,
        event=event,
        state=str(fix_run.state),
        stage=str(fix_run.stage or ""),
        step=str(fix_run.step or ""),
        queue=queue,
        eval_grading=eval_grading,
    )
    transaction.on_commit(callback, robust=True)


def schedule_epoch_queue_changed(
    *,
    organization_id: Any,
    workspace_id: Any = None,
    affected_fix_run_ids: Sequence[Any] = (),
    environment_ids: Sequence[Any] = (),
) -> None:
    """Publish a debounced ``epoch_queue_changed`` notification after commit."""
    ids = tuple(str(one) for one in affected_fix_run_ids if one is not None)
    if not ids:
        return
    env_ids = tuple(
        dict.fromkeys(str(one) for one in environment_ids if one is not None)
    )
    callback = partial(
        notify_epoch_queue_changed,
        organization_id=str(organization_id),
        workspace_id=str(workspace_id) if workspace_id else None,
        affected_fix_run_ids=ids,
        environment_ids=env_ids,
    )
    transaction.on_commit(callback, robust=True)


def schedule_issue_epoch_update(job: Any) -> None:
    """Snapshot ``job`` fields now and publish an ``issue_epoch_update`` after commit."""
    callback = partial(
        notify_issue_epoch_update,
        job_id=str(job.id),
        organization_id=str(job.organization_id),
        environment_id=str(job.environment_id),
        workspace_id=str(job.workspace_id) if job.workspace_id else None,
        fix_run_id=str(job.fix_run_id) if job.fix_run_id else None,
    )
    transaction.on_commit(callback, robust=True)


def notify_environment_update(
    *,
    organization_id: Any,
    resource: EnvironmentUpdateResource | str,
    workspace_id: Any = None,
    environment_id: Any = None,
    job_id: Any = None,
    run_test_id: Any = None,
    test_execution_id: Any = None,
    call_execution_id: Any = None,
    review_id: Any = None,
    import_id: Any = None,
    ask_id: Any = None,
    progress_id: Any = None,
    agent_definition_id: Any = None,
    agent_version_id: Any = None,
    state: Any = None,
    stage: Any = None,
) -> None:
    """Publish a minimal ID/status-only Environment update to its org/workspace group."""
    if organization_id is None:
        return
    resource_value = (
        resource.value
        if isinstance(resource, EnvironmentUpdateResource)
        else str(resource)
    )
    if agent_definition_id is None and _names_an_agent(
        resource_value, environment_id, job_id
    ):
        agent_definition_id = _environment_agent_id(environment_id)
    data: dict[str, Any] = {
        "resource": resource_value,
        "organization_id": str(organization_id),
        "workspace_id": str(workspace_id) if workspace_id is not None else None,
    }
    optional_fields = (
        ("environment_id", environment_id),
        ("job_id", job_id),
        ("run_test_id", run_test_id),
        ("test_execution_id", test_execution_id),
        ("call_execution_id", call_execution_id),
        ("review_id", review_id),
        ("import_id", import_id),
        ("ask_id", ask_id),
        ("progress_id", progress_id),
        ("agent_definition_id", agent_definition_id),
        ("agent_version_id", agent_version_id),
        ("state", state),
        ("stage", stage),
    )
    for field_name, field_value in optional_fields:
        if field_value is not None:
            data[field_name] = str(field_value)
    payload = {
        "type": "environment_update",
        "data": data,
    }
    group_name = environment_updates_group(organization_id, workspace_id)
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(
            group_name,
            {"type": "environment_update", "payload": payload},
        )
    except Exception:
        logger.exception(
            "environment_ws_notify_failed",
            resource=resource_value,
            organization_id=str(organization_id),
            workspace_id=str(workspace_id) if workspace_id is not None else None,
        )


def schedule_environment_update(
    *,
    organization_id: Any,
    resource: EnvironmentUpdateResource | str,
    workspace_id: Any = None,
    environment_id: Any = None,
    job_id: Any = None,
    run_test_id: Any = None,
    test_execution_id: Any = None,
    call_execution_id: Any = None,
    review_id: Any = None,
    import_id: Any = None,
    ask_id: Any = None,
    progress_id: Any = None,
    agent_definition_id: Any = None,
    agent_version_id: Any = None,
    state: Any = None,
    stage: Any = None,
) -> None:
    """Snapshot fields now and publish an ``environment_update`` after commit."""
    if organization_id is None:
        return
    callback = partial(
        notify_environment_update,
        organization_id=str(organization_id),
        resource=resource,
        workspace_id=str(workspace_id) if workspace_id is not None else None,
        environment_id=str(environment_id) if environment_id is not None else None,
        job_id=str(job_id) if job_id is not None else None,
        run_test_id=str(run_test_id) if run_test_id is not None else None,
        test_execution_id=(
            str(test_execution_id) if test_execution_id is not None else None
        ),
        call_execution_id=(
            str(call_execution_id) if call_execution_id is not None else None
        ),
        review_id=str(review_id) if review_id is not None else None,
        import_id=str(import_id) if import_id is not None else None,
        ask_id=str(ask_id) if ask_id is not None else None,
        progress_id=str(progress_id) if progress_id is not None else None,
        agent_definition_id=(
            str(agent_definition_id) if agent_definition_id is not None else None
        ),
        agent_version_id=(
            str(agent_version_id) if agent_version_id is not None else None
        ),
        state=str(state) if state is not None else None,
        stage=str(stage) if stage is not None else None,
    )
    transaction.on_commit(callback, robust=True)


def import_update_scheduled(import_id: Any) -> bool:
    """Whether this transaction already publishes an EVIDENCE_IMPORT update for the
    import when it commits. One rolled back with its savepoint no longer counts."""
    return any(
        isinstance(callback, partial)
        and callback.func is notify_environment_update
        and callback.keywords["resource"] == EnvironmentUpdateResource.EVIDENCE_IMPORT
        and callback.keywords["import_id"] == str(import_id)
        for _savepoints, callback, _robust in transaction.get_connection().run_on_commit
    )


def schedule_test_execution_update(
    test_execution_id: Any,
    *,
    state: Any = None,
    call_execution_id: Any = None,
) -> None:
    """Publish a SIMULATION_RUN update for a TestExecution after commit."""
    from simulate.models.test_execution import TestExecution

    row = (
        TestExecution.no_workspace_objects.filter(id=test_execution_id)
        .values(
            "run_test_id",
            "run_test__organization_id",
            "run_test__workspace_id",
            "status",
        )
        .first()
    )
    if row is None:
        return
    schedule_environment_update(
        organization_id=row["run_test__organization_id"],
        workspace_id=row["run_test__workspace_id"],
        resource=EnvironmentUpdateResource.SIMULATION_RUN,
        run_test_id=row["run_test_id"],
        test_execution_id=test_execution_id,
        call_execution_id=call_execution_id,
        state=state if state is not None else row["status"],
    )


def schedule_agent_runtime_update(
    runtime: Any,
    *,
    state: Any = None,
    stage: Any = None,
) -> None:
    """Publish a VERSIONING update for a HarnessAgentVersionRuntime after commit."""
    if runtime is None:
        return
    schedule_environment_update(
        organization_id=runtime.organization_id,
        workspace_id=runtime.workspace_id,
        resource=EnvironmentUpdateResource.VERSIONING,
        agent_definition_id=runtime.agent_definition_id,
        agent_version_id=runtime.agent_version_id,
        state=state if state is not None else runtime.preflight_status,
        stage=stage,
    )
