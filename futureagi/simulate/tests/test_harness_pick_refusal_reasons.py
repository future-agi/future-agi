"""A refused version pick logs one reason code server side; the response reads the
same whatever the reason."""

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from structlog.testing import capture_logs

from simulate.models import HarnessAgentVersionRuntime
from simulate.services.harness_agent_versions import require_agent_pick
from simulate.services.harness_readiness.report import require_environments_agent
from simulate.services.harness_scenario_actions import (
    _environment_piece,
    resolve_versions,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    not_pickable,
    require_active_pick,
)

Status = HarnessAgentVersionRuntime.PreflightStatus
SERVICE = "simulate.services.harness_agent_versions"
READ = "simulate.services.harness_versioning.read"
REPORT = "simulate.services.harness_readiness.report"
MODELS = {"environment": "HarnessEnvironmentVersion", "suite": "HarnessSuiteVersion"}
REFUSAL = "This older agent version can't be run on its own"
NOT_PICKABLE = {
    "error": "version_not_pickable",
    "message": "This agent version can't be picked for this environment",
    "retryable": False,
    "piece": "agent",
}
OWN_DEFINITION = uuid.uuid4()


def _refuse(*, pickable, allowed, in_lineage, runtime, owned=False, in_scope=True):
    """Run require_agent_pick with its predicates fixed; the refusal and the log.
    An ``owned`` agent's lineage here holds none of its versions."""
    environment = SimpleNamespace(id=uuid.uuid4())
    version_id = uuid.uuid4()
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                f"{SERVICE}.lineage_version_ids",
                side_effect=lambda *_: set() if owned else None,
            )
        )
        stack.enter_context(patch(f"{READ}.version_in_scope", return_value=in_scope))
        stack.enter_context(patch(f"{SERVICE}._side_row", return_value=runtime))
        stack.enter_context(
            patch(
                "simulate.services.hosted_harness.agent_version_pickable",
                return_value=pickable,
            )
        )
        stack.enter_context(
            patch(f"{SERVICE}.agent_pick_allowed", return_value=allowed)
        )
        stack.enter_context(patch(f"{SERVICE}.environment_owned", return_value=owned))
        stack.enter_context(patch(f"{READ}.agent_in_lineage", return_value=in_lineage))
        stack.enter_context(
            patch(
                f"{READ}.environment_agent_definition_id", return_value=OWN_DEFINITION
            )
        )
        logs = stack.enter_context(capture_logs())
        with pytest.raises(HostedHarnessError) as refused:
            require_agent_pick(environment, version_id, refusal=REFUSAL)
    refusals = [entry for entry in logs if entry["event"] == "harness_pick_refused"]
    assert str(version_id) not in repr(logs)
    return environment, refused.value, refusals


def _runtime(status, definition_id=OWN_DEFINITION):
    return SimpleNamespace(preflight_status=status, agent_definition_id=definition_id)


def _logged(environment, reason, piece="agent"):
    return [
        {
            "event": "harness_pick_refused",
            "log_level": "info",
            "job_id": str(environment.id),
            "piece": piece,
            "reason": reason,
        }
    ]


def _refusals(logs):
    return [entry for entry in logs if entry["event"] == "harness_pick_refused"]


@pytest.mark.parametrize(
    ("in_lineage", "runtime", "owned", "in_scope", "reason"),
    [
        # Not a version of this environment's agent at all.
        (False, None, False, True, "out_of_lineage"),
        (False, _runtime(Status.PASSED, uuid.uuid4()), True, True, "out_of_lineage"),
        # A connected agent's version this environment's lineage does not reach.
        (False, _runtime(Status.PASSED), False, True, "out_of_lineage"),
        # Another environment's version of an agent environments share.
        (False, _runtime(Status.PASSED), True, True, "held_by_other_env"),
        # That agent's version refused for its scope: deleted, or another workspace's.
        (False, _runtime(Status.PASSED), True, False, "out_of_lineage"),
        # This agent's version, whose check has not passed.
        (True, _runtime(Status.FAILED), False, True, "not_passed"),
        (True, _runtime(Status.PENDING), True, True, "not_passed"),
    ],
)
def test_an_unpickable_version_logs_its_reason_and_reads_the_same(
    in_lineage, runtime, owned, in_scope, reason
):
    environment, refused, refusals = _refuse(
        pickable=False,
        allowed=True,
        in_lineage=in_lineage,
        runtime=runtime,
        owned=owned,
        in_scope=in_scope,
    )

    assert refused.status_code == 422
    assert refused.as_dict() == NOT_PICKABLE
    assert refusals == _logged(environment, reason)


@pytest.mark.parametrize("status", [Status.LEGACY, None])
def test_a_legacy_version_outside_the_default_lineage_logs_out_of_lineage(status):
    runtime = None if status is None else _runtime(status)
    environment, refused, refusals = _refuse(
        pickable=True, allowed=False, in_lineage=True, runtime=runtime
    )

    assert refused.status_code == 422
    assert refused.as_dict() == {
        "error": "version_not_pickable",
        "message": REFUSAL,
        "retryable": False,
        "piece": "agent",
    }
    assert refusals == _logged(environment, "out_of_lineage")


def test_a_pickable_version_logs_nothing():
    with ExitStack() as stack:
        stack.enter_context(patch(f"{SERVICE}._side_row", return_value=None))
        stack.enter_context(
            patch(
                "simulate.services.hosted_harness.agent_version_pickable",
                return_value=True,
            )
        )
        stack.enter_context(patch(f"{SERVICE}.agent_pick_allowed", return_value=True))
        logs = stack.enter_context(capture_logs())
        require_agent_pick(
            SimpleNamespace(id=uuid.uuid4()), uuid.uuid4(), refusal=REFUSAL
        )

    assert [entry for entry in logs if entry["event"] == "harness_pick_refused"] == []


@pytest.mark.parametrize("piece", ["environment", "suite"])
def test_a_pick_that_is_not_an_active_version_logs_out_of_lineage(piece):
    environment = SimpleNamespace(id=uuid.uuid4())
    model = MagicMock()
    model.no_workspace_objects.filter.return_value.exists.return_value = False
    with (
        patch(f"simulate.models.{MODELS[piece]}", model),
        capture_logs() as logs,
        pytest.raises(HostedHarnessError) as refused,
    ):
        require_active_pick(environment, piece, uuid.uuid4(), uuid.uuid4())

    assert refused.value.as_dict()["piece"] == piece
    assert _refusals(logs) == _logged(environment, "out_of_lineage", piece)


@pytest.mark.parametrize("piece", ["environment", "suite"])
def test_a_version_this_environment_does_not_hold_logs_out_of_lineage(piece):
    environment = SimpleNamespace(id=uuid.uuid4())
    model = MagicMock()
    model._base_manager.filter.return_value.first.return_value = None
    with capture_logs() as logs, pytest.raises(HostedHarnessError) as refused:
        _environment_piece(piece, model, environment, str(uuid.uuid4()), None)

    assert refused.value.as_dict()["piece"] == piece
    assert _refusals(logs) == _logged(environment, "out_of_lineage", piece)


def _environments_agent(*, discarded, in_lineage):
    """Patch require_environments_agent's two reads."""
    runtime = MagicMock()
    runtime.no_workspace_objects.filter.return_value.exists.return_value = discarded
    stack = ExitStack()
    stack.enter_context(patch(f"{REPORT}.HarnessAgentVersionRuntime", runtime))
    stack.enter_context(patch(f"{REPORT}.agent_in_lineage", return_value=in_lineage))
    return stack


@pytest.mark.parametrize(
    ("discarded", "in_lineage", "reason"),
    [
        (True, True, "discarded"),
        (True, False, "out_of_lineage"),
        (False, False, "out_of_lineage"),
    ],
)
def test_an_agent_version_not_this_environments_logs_its_reason(
    discarded, in_lineage, reason
):
    environment = SimpleNamespace(id=uuid.uuid4())
    with (
        _environments_agent(discarded=discarded, in_lineage=in_lineage),
        capture_logs() as logs,
        pytest.raises(HostedHarnessError) as refused,
    ):
        require_environments_agent(environment, uuid.uuid4())

    assert refused.value.as_dict() == NOT_PICKABLE
    assert _refusals(logs) == _logged(environment, reason)


def test_this_environments_agent_version_logs_nothing():
    with (
        _environments_agent(discarded=False, in_lineage=True),
        capture_logs() as logs,
    ):
        require_environments_agent(SimpleNamespace(id=uuid.uuid4()), uuid.uuid4())

    assert _refusals(logs) == []


def test_a_resolved_agent_refusal_logs_once():
    # The refusal is re-raised by resolve_versions; only its decision logs.
    environment = SimpleNamespace(id=uuid.uuid4())
    with (
        _environments_agent(discarded=False, in_lineage=False),
        capture_logs() as logs,
        pytest.raises(HostedHarnessError) as refused,
    ):
        resolve_versions(environment, {"agent_version_id": str(uuid.uuid4())})

    assert refused.value.as_dict() == NOT_PICKABLE
    assert _refusals(logs) == _logged(environment, "out_of_lineage")


def test_an_agent_id_that_is_not_one_logs_out_of_lineage():
    environment = SimpleNamespace(id=uuid.uuid4())
    with (
        patch(
            f"{REPORT}.require_environments_agent",
            side_effect=ValueError("synthetic"),
        ),
        capture_logs() as logs,
        pytest.raises(HostedHarnessError) as refused,
    ):
        resolve_versions(environment, {"agent_version_id": "not-an-id"})

    assert refused.value.as_dict() == NOT_PICKABLE
    assert _refusals(logs) == _logged(environment, "out_of_lineage")


def test_not_pickable_without_a_reason_logs_nothing_and_reads_the_same():
    with capture_logs() as logs:
        refused = not_pickable("suite")

    assert logs == []
    assert refused.status_code == 422
    assert refused.as_dict() == {
        "error": "version_not_pickable",
        "message": "This suite version can't be picked for this environment",
        "retryable": False,
        "piece": "suite",
    }
