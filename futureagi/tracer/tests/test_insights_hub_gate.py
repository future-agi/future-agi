"""The Insights hub's server switch.

On by default everywhere (Cloud and self-hosted), independent of PostHog.
Set ``INSIGHTS_HUB=off`` to disable it; missing organizations always read off.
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


def _flag(monkeypatch, answer):
    """PostHog answers ``answer``; returns the calls it was asked."""
    asked: list = []

    def flag(name, distinct_id, groups=None):
        asked.append((name, distinct_id, groups))
        return answer

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    return asked


@pytest.mark.parametrize("deployment", ["", "DEV", "US", " eu "])
@pytest.mark.parametrize("on", [True, False])
def test_every_deployment_follows_the_setting_and_never_asks_posthog(
    deployment, on, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = deployment
    settings.INSIGHTS_HUB = on
    asked = _flag(monkeypatch, not on)
    assert gate.enabled_for(ORGANIZATION, USER) is on
    assert asked == []


def test_without_the_setting_it_defaults_to_on(settings):
    del settings.INSIGHTS_HUB
    assert gate.enabled_for(ORGANIZATION, USER) is True


def test_hosted_stays_on_without_posthog_or_when_posthog_raises(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.INSIGHTS_HUB = True
    monkeypatch.setattr(posthog_tracker, "client", None)
    assert gate.enabled_for(ORGANIZATION, USER) is True

    def unreachable(*args, **kwargs):
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", unreachable)
    assert gate.enabled_for(ORGANIZATION, USER) is True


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


def test_the_setting_is_on_by_default_unless_turned_off():
    assert _setting_with(None) is True
    assert _setting_with("") is True
    assert _setting_with(" On ") is True
    assert _setting_with("off") is False
    assert _setting_with("yes") is False
