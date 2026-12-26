"""on_unless_turned_off: what a deployment's environment value does to a switch.

The environment is set as a deployment sets it, never with a settings override:
an override hides a value that nothing reads.
"""

import uuid

import pytest
from django.test import override_settings

from model_hub.services.experiment_run_sources import (
    AGENTS_TURNED_OFF,
    experiment_run_sources,
)
from model_hub.services.experiment_target_admission import (
    AgentTargetNotQualified,
    ensure_agent_worker_admitted,
)
from model_hub.services.file_import_admission import previewed_json_enabled
from tfc.utils.default_on import on_unless_turned_off

pytestmark = pytest.mark.unit

STARS = "DSX_DATASET_STARS_ENABLED"
AGENTS = "DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED"


@pytest.mark.parametrize("value", ["", " \t ", "true", " TRUE ", "1", "yes", "on"])
def test_a_blank_or_on_value_keeps_the_switch_on(monkeypatch, value):
    monkeypatch.setenv(STARS, value)
    assert on_unless_turned_off(STARS) is True


def test_an_unset_switch_is_on(monkeypatch):
    monkeypatch.delenv(STARS, raising=False)
    assert on_unless_turned_off(STARS) is True


@pytest.mark.parametrize("value", ["false", "False", "0", "no", "off", "ture"])
def test_any_other_value_turns_the_switch_off(monkeypatch, value):
    monkeypatch.setenv(STARS, value)
    assert on_unless_turned_off(STARS) is False


@pytest.mark.parametrize(("env", "override"), [("false", True), ("true", False)])
def test_a_settings_override_decides_before_the_environment(monkeypatch, env, override):
    monkeypatch.setenv(STARS, env)
    with override_settings(**{STARS: override}):
        assert on_unless_turned_off(STARS) is override


@pytest.mark.parametrize(("value", "enabled"), [("true", True), ("false", False)])
def test_the_upload_preview_reader_follows_the_environment(monkeypatch, value, enabled):
    monkeypatch.setenv("DSX_PREVIEWED_JSON_UPLOAD_ENABLED", value)
    assert previewed_json_enabled() is enabled


def test_agent_experiments_can_be_turned_off_in_the_environment(monkeypatch):
    def agent():
        return experiment_run_sources(uuid.uuid4())["sources"]["agent"]

    monkeypatch.setenv(AGENTS, "true")
    assert agent() == {"available": True, "reason": None}

    monkeypatch.setenv(AGENTS, "false")
    assert agent() == {"available": False, "reason": AGENTS_TURNED_OFF}
    # The run refuses before it reads the experiment.
    with pytest.raises(AgentTargetNotQualified):
        ensure_agent_worker_admitted(
            experiment_id=uuid.uuid4(),
            dataset_id=uuid.uuid4(),
            experiment_agent_config_id=uuid.uuid4(),
        )
