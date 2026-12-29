"""The Insights hub's server switch. A self-hosted install reads the
INSIGHTS_HUB setting and never asks PostHog; a hosted one reads the
insightsHub flag for the organization's group and ignores the setting.
Anything that cannot be decided reads as off: no organization, PostHog not
configured, a flag call that fails or a flag with no value.
"""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from analytics.posthog_util import posthog_tracker
from tracer.services.insights_hub import gate

ORGANIZATION = SimpleNamespace(pk="org-1")
USER = SimpleNamespace(pk="user-1")
GROUP = {"organization": "org-1"}


def _flag(monkeypatch, answer):
    """PostHog answers ``answer``; returns the calls it was asked."""
    asked: list = []

    def flag(name, distinct_id, groups=None):
        asked.append((name, distinct_id, groups))
        return answer

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    return asked


@pytest.mark.parametrize("on", [True, False])
def test_a_self_hosted_install_reads_the_setting_and_never_asks(
    on, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.INSIGHTS_HUB = on
    # The flag says the opposite, so only the setting can decide.
    asked = _flag(monkeypatch, not on)
    assert gate.enabled_for(ORGANIZATION, USER) is on
    assert asked == []


@pytest.mark.parametrize("deployment", ["DEV", "US", " eu "])
def test_a_hosted_deployment_asks_for_the_organizations_group(
    deployment, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = deployment
    settings.INSIGHTS_HUB = False
    asked = _flag(monkeypatch, True)
    assert gate.enabled_for(ORGANIZATION, USER) is True
    assert asked == [("insightsHub", "user-1", GROUP)]


def test_without_a_user_the_flag_is_asked_for_the_organization(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.INSIGHTS_HUB = False
    asked = _flag(monkeypatch, True)
    assert gate.enabled_for(ORGANIZATION) is True
    assert asked == [("insightsHub", "org-1", GROUP)]


@pytest.mark.parametrize("answer", [False, None])
def test_a_hosted_deployment_ignores_the_setting(answer, settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.INSIGHTS_HUB = True
    asked = _flag(monkeypatch, answer)
    assert gate.enabled_for(ORGANIZATION, USER) is False
    assert asked


def test_a_hosted_deployment_without_posthog_is_off(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.INSIGHTS_HUB = True
    monkeypatch.setattr(posthog_tracker, "client", None)
    assert gate.enabled_for(ORGANIZATION, USER) is False


def test_a_flag_call_that_fails_is_off(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.INSIGHTS_HUB = True

    def unreachable(*args, **kwargs):
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", unreachable)
    assert gate.enabled_for(ORGANIZATION, USER) is False


@pytest.mark.parametrize("deployment", ["", "DEV"])
def test_the_switch_is_off_without_an_organization(deployment, settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = deployment
    settings.INSIGHTS_HUB = True
    asked = _flag(monkeypatch, True)
    assert gate.enabled_for(None, USER) is False
    assert asked == []


def test_a_request_is_read_for_its_organization_or_its_users(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.INSIGHTS_HUB = True
    resolved = SimpleNamespace(organization=ORGANIZATION, user=USER)
    assert gate.insights_hub_enabled(resolved) is True
    fallback = SimpleNamespace(user=SimpleNamespace(pk=1, organization=ORGANIZATION))
    assert gate.insights_hub_enabled(fallback) is True
    nowhere = SimpleNamespace(user=SimpleNamespace(pk=1, organization=None))
    assert gate.insights_hub_enabled(nowhere) is False


def _setting_with(value):
    """INSIGHTS_HUB as the settings module reads it, imported fresh with the
    environment variable set to ``value`` (unset for None)."""
    env = {k: v for k, v in os.environ.items() if k != "INSIGHTS_HUB"}
    if value is not None:
        env["INSIGHTS_HUB"] = value
    code = (
        "import importlib, json, os;"
        "m = importlib.import_module(os.environ['DJANGO_SETTINGS_MODULE']);"
        "print(json.dumps(m.INSIGHTS_HUB))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_setting_is_off_unless_turned_on():
    assert _setting_with(None) is False
    assert _setting_with(" On ") is True
    assert _setting_with("yes") is False
