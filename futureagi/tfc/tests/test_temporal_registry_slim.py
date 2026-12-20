"""Slim-image behavior of the temporal workflow registry.

On the slim OSS image the `voice` extra's packages are stripped, so
importing `ee.voice.temporal.workflows.*` raises ImportError. Historically
one try/except wrapped BOTH the voice workflows and the simulation
orchestrators (TestExecutionWorkflow / RerunCoordinatorWorkflow), so a
voice-side ImportError silently unregistered the orchestrators too.
(Note: hosted text simulation routes through SimulationRunnerWorkflow —
these orchestrators are the native voice/dispatch path — so the split is
defense in depth for every caller that still dispatches them directly,
not a text-sim-was-broken fix.) The registry now registers them in
separate guarded blocks; this test simulates the slim image by blocking
`ee.voice` imports and asserts the orchestrators still register on the
`tasks_l` queue.
"""

from __future__ import annotations

import importlib.abc
import sys

import pytest

from tfc.temporal.common import registry


class _BlockEeVoice(importlib.abc.MetaPathFinder):
    """Meta-path finder that makes any `ee.voice*` import fail, the way it
    does on a slim image where the voice extra's deps are absent."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "ee.voice" or fullname.startswith("ee.voice."):
            raise ImportError(f"blocked to simulate slim image: {fullname}")
        return None


@pytest.fixture
def slim_registry():
    """Fresh registry state with ee.voice imports blocked; restores
    everything (registry contents, flag, sys.modules, meta_path) after."""
    saved_workflows = dict(registry._workflow_registry)
    saved_flag = registry._workflows_registered
    registry._workflow_registry.clear()
    registry._workflows_registered = False

    purged = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == "ee.voice" or name.startswith("ee.voice.")
    }
    blocker = _BlockEeVoice()
    sys.meta_path.insert(0, blocker)
    try:
        yield registry
    finally:
        sys.meta_path.remove(blocker)
        sys.modules.update(purged)
        registry._workflow_registry.clear()
        registry._workflow_registry.update(saved_workflows)
        registry._workflows_registered = saved_flag


def test_orchestrators_register_without_voice_extra(slim_registry):
    workflows = slim_registry.get_workflows_for_queue("tasks_l")
    names = {w.__name__ for w in workflows}

    # Simulation orchestrators must survive the missing voice extra.
    assert "TestExecutionWorkflow" in names
    assert "RerunCoordinatorWorkflow" in names

    # Voice workflows are legitimately absent on the slim image.
    assert "CallExecutionWorkflow" not in names
    assert "CallDispatcherWorkflow" not in names
    assert "PhoneNumberDispatcherWorkflow" not in names


def test_voice_workflows_register_when_ee_voice_importable():
    """Inverse guard: in a full (all-extras) environment the voice
    workflows do register — the split must not drop them."""
    saved_workflows = dict(registry._workflow_registry)
    saved_flag = registry._workflows_registered
    registry._workflow_registry.clear()
    registry._workflows_registered = False
    try:
        names = {w.__name__ for w in registry.get_workflows_for_queue("tasks_l")}
    finally:
        registry._workflow_registry.clear()
        registry._workflow_registry.update(saved_workflows)
        registry._workflows_registered = saved_flag

    assert {
        "TestExecutionWorkflow",
        "RerunCoordinatorWorkflow",
        "CallExecutionWorkflow",
        "CallDispatcherWorkflow",
        "PhoneNumberDispatcherWorkflow",
    } <= names


class _BlockAllEe(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "ee" or fullname.startswith("ee."):
            raise ModuleNotFoundError(
                f"blocked to simulate OSS image: {fullname}", name=fullname
            )
        return None


def test_split_runner_queues_register_isolated_workflows_and_activities_without_ee():
    saved_workflows = dict(registry._workflow_registry)
    saved_wf_flag = registry._workflows_registered
    saved_activities = dict(registry._activity_registry)
    saved_act_flag = registry._activities_registered
    registry._workflow_registry.clear()
    registry._workflows_registered = False
    registry._activity_registry.clear()
    registry._activities_registered = False

    purged = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == "ee" or name.startswith("ee.")
    }
    blocker = _BlockAllEe()
    sys.meta_path.insert(0, blocker)
    try:
        launch_workflows = {
            w.__name__
            for w in registry.get_workflows_for_queue("simulation_runner_launch")
        }
        launch_activities = {
            getattr(a, "__temporal_activity_definition", None).name
            for a in registry.get_activities_for_queue("simulation_runner_launch")
        }
        poll_workflows = {
            w.__name__
            for w in registry.get_workflows_for_queue("simulation_runner_poll")
        }
        poll_activities = {
            getattr(a, "__temporal_activity_definition", None).name
            for a in registry.get_activities_for_queue("simulation_runner_poll")
        }
        runner_workflows = {
            w.__name__ for w in registry.get_workflows_for_queue("simulation_runner")
        }
        runner_activities = {
            getattr(a, "__temporal_activity_definition", None).name
            for a in registry.get_activities_for_queue("simulation_runner")
        }
    finally:
        sys.meta_path.remove(blocker)
        sys.modules.update(purged)
        registry._workflow_registry.clear()
        registry._workflow_registry.update(saved_workflows)
        registry._workflows_registered = saved_wf_flag
        registry._activity_registry.clear()
        registry._activity_registry.update(saved_activities)
        registry._activities_registered = saved_act_flag

    assert launch_workflows == set()
    assert launch_activities == {
        "launch_agent_fix_sandbox",
        "launch_hosted_harness_job",
    }

    assert poll_workflows == {"HostedHarnessGatewayWorkflow"}
    assert poll_activities == {
        "acquire_hosted_harness_slot",
        "cancel_waiting_hosted_harness_job",
        "recover_or_release_hosted_harness_launch",
        "poll_hosted_harness_attempt",
        "cancel_hosted_harness_attempt",
        "record_hosted_harness_launch_failure",
    }

    assert {
        "HostedHarnessGatewayWorkflow",
        "SimulationRunnerWorkflow",
    } <= runner_workflows
    assert {
        "acquire_hosted_harness_slot",
        "cancel_waiting_hosted_harness_job",
        "recover_or_release_hosted_harness_launch",
        "launch_hosted_harness_job",
        "poll_hosted_harness_attempt",
        "cancel_hosted_harness_attempt",
        "record_hosted_harness_launch_failure",
        "run_hosted_sdk_job",
    } <= runner_activities
