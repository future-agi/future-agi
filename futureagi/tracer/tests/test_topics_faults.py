"""The Topics fault switch (tracer/services/topics/faults.py) and its
``manage.py topics_fault`` command.

The switch opens only with all four locks open: the setting, ENV_TYPE local
or test in settings, no production or staging ENV_TYPE in the environment,
and no hosted region. While it is shut nothing reads the cache for it. An
arming is scoped by project and Explore view, lasts the seconds it was given
and round-trips through status and disarm. No database is needed.
"""

from __future__ import annotations

import io
import json
import uuid
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError

from tracer.services.topics import faults

PROJECT = str(uuid.uuid4())
OTHER = str(uuid.uuid4())


def wipe():
    # Straight through the cache, never faults.cache, which some tests fake.
    for read in faults.READS:
        cache.delete(f"{faults.KEY_PREFIX}:{read}")


@pytest.fixture(autouse=True)
def cleared():
    """Each test starts and ends with nothing armed."""
    wipe()
    yield
    wipe()


@pytest.fixture
def shut(settings, monkeypatch):
    """Every lock open but the setting, which production keeps off."""
    settings.TOPICS_FAULT_SWITCH = False
    settings.ENV_TYPE = "local"
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.setenv("ENV_TYPE", "test")
    return settings


@pytest.fixture
def switch_open(shut):
    """All four locks open, whatever the machine running the tests sets."""
    shut.TOPICS_FAULT_SWITCH = True
    return shut


def plant(read="overview", **arming):
    """An arming written straight to the cache, as a stray key would be."""
    base = {"project_id": None, "view": None, "until": "2099-01-01T00:00:00+00:00"}
    cache.set(f"{faults.KEY_PREFIX}:{read}", {**base, **arming}, 60)


# ─── The locks ───────────────────────────────────────────────────────────────
def test_the_switch_is_shut_by_default(shut):
    assert shut.TOPICS_FAULT_SWITCH is False
    assert faults.allowed() is False


def test_the_setting_alone_does_not_open_it(settings, monkeypatch):
    settings.TOPICS_FAULT_SWITCH = True
    settings.ENV_TYPE = "production"
    settings.CLOUD_DEPLOYMENT = "US"
    monkeypatch.setenv("ENV_TYPE", "production")
    assert faults.allowed() is False


@pytest.mark.parametrize("env_type", ["prod", "production", "staging", " Prod "])
def test_a_production_environment_keeps_it_shut(switch_open, monkeypatch, env_type):
    # settings.ENV_TYPE still says local.
    monkeypatch.setenv("ENV_TYPE", env_type)
    assert switch_open.ENV_TYPE == "local"
    assert faults.allowed() is False


@pytest.mark.parametrize("env_type", ["production", "staging", ""])
def test_settings_outside_local_or_test_keep_it_shut(switch_open, env_type):
    switch_open.ENV_TYPE = env_type
    assert faults.allowed() is False


def test_a_hosted_region_keeps_it_shut(switch_open, monkeypatch):
    switch_open.CLOUD_DEPLOYMENT = "eu"
    assert faults.allowed() is False
    switch_open.CLOUD_DEPLOYMENT = ""
    monkeypatch.setattr(faults, "is_cloud_env", lambda deployment: True)
    assert faults.allowed() is False


def test_it_opens_only_with_every_lock_open(switch_open, monkeypatch):
    assert faults.allowed() is True
    switch_open.ENV_TYPE = "test"
    monkeypatch.delenv("ENV_TYPE", raising=False)
    assert faults.allowed() is True
    # A value that only looks on is not on.
    switch_open.TOPICS_FAULT_SWITCH = "1"
    assert faults.allowed() is False


# ─── Arming and reading ──────────────────────────────────────────────────────
def test_a_shut_switch_ignores_a_stray_key_without_reading_the_cache(
    shut, monkeypatch
):
    plant("overview")
    plant("explore", view="spend")
    assert faults.armed("overview", PROJECT) is False
    faults.trip("explore", PROJECT, view="spend")

    def no_read(key):
        raise AssertionError("a shut switch must not read the cache")

    monkeypatch.setattr(faults, "cache", SimpleNamespace(get=no_read))
    assert faults.armed("overview", PROJECT) is False


def test_arming_needs_the_switch_open(shut):
    with pytest.raises(PermissionError, match="locked"):
        faults.arm("overview", seconds=60)


def test_an_arming_is_scoped_by_project_and_view(switch_open):
    faults.arm("explore", seconds=60, project_id=uuid.UUID(PROJECT), view="spend")
    # Views pass the project's UUID; the command passes its text.
    assert faults.armed("explore", uuid.UUID(PROJECT), view="spend") is True
    assert faults.armed("explore", PROJECT, view="spend") is True
    assert faults.armed("explore", OTHER, view="spend") is False
    assert faults.armed("explore", PROJECT, view="trends") is False
    assert faults.armed("explore", PROJECT) is False
    assert faults.armed("overview", PROJECT) is False
    with pytest.raises(faults.InjectedFault):
        faults.trip("explore", PROJECT, view="spend")
    faults.trip("explore", PROJECT, view="trends")


def test_an_unscoped_arming_fails_every_project(switch_open):
    faults.arm("changes", seconds=60)
    assert faults.armed("changes", PROJECT) is True
    assert faults.armed("changes", OTHER) is True
    assert faults.armed("overview", PROJECT) is False
    assert faults.armed("nonsense", PROJECT) is False


def test_an_arming_expires_with_the_seconds_it_was_given(switch_open, monkeypatch):
    stored = []
    monkeypatch.setattr(
        faults,
        "cache",
        SimpleNamespace(set=lambda key, value, timeout: stored.append((key, timeout))),
    )
    arming = faults.arm("changes", seconds=45, project_id=PROJECT)
    assert stored == [("topics-fault:v1:changes", 45)]
    assert arming["project_id"] == PROJECT
    assert arming["view"] is None
    assert arming["until"]


@pytest.mark.parametrize("seconds", [0, 601, -5, True])
def test_an_arming_lasts_one_second_to_ten_minutes(switch_open, seconds):
    with pytest.raises(ValueError):
        faults.arm("overview", seconds=seconds)
    assert faults.status() == {}


def test_only_explore_takes_a_view_and_reads_are_known(switch_open):
    with pytest.raises(ValueError):
        faults.arm("overview", seconds=60, view="spend")
    with pytest.raises(ValueError):
        faults.arm("everything", seconds=60)
    faults.arm("overview", seconds=faults.MAX_SECONDS)
    assert set(faults.status()) == {"overview"}


def test_disarm_and_status_round_trip(switch_open):
    faults.arm("overview", seconds=60, project_id=PROJECT)
    faults.arm("explore", seconds=60, view="spend")
    status = faults.status()
    assert set(status) == {"overview", "explore"}
    assert status["overview"]["project_id"] == PROJECT
    assert status["explore"]["view"] == "spend"
    assert faults.disarm("overview") == ["overview"]
    assert set(faults.status()) == {"explore"}
    assert faults.disarm() == ["explore"]
    assert faults.status() == {}
    assert faults.disarm() == []
    with pytest.raises(ValueError):
        faults.disarm("everything")


def test_a_cache_that_cant_be_read_counts_as_not_armed(switch_open, monkeypatch):
    def broken(key):
        raise ConnectionError("cache down")

    monkeypatch.setattr(faults, "cache", SimpleNamespace(get=broken))
    assert faults.armed("overview", PROJECT) is False
    faults.trip("overview", PROJECT)


# ─── The command ─────────────────────────────────────────────────────────────
def command(*args):
    out = io.StringIO()
    call_command("topics_fault", *args, stdout=out)
    lines = out.getvalue().strip().splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


def test_the_command_is_refused_while_the_switch_is_shut(shut):
    for args in (("overview",), ("--clear",), ("--status",)):
        with pytest.raises(CommandError, match="TOPICS_FAULT_SWITCH=1"):
            command(*args)
    assert faults.status() == {}


def test_the_command_arms_a_read_and_prints_one_json_line(switch_open):
    out = command("changes", "--seconds", "90", "--project", PROJECT)
    assert out["armed"] == "changes"
    assert out["project_id"] == PROJECT
    assert out["view"] is None
    assert out["until"]
    assert faults.armed("changes", uuid.UUID(PROJECT)) is True
    assert faults.armed("changes", OTHER) is False
    status = command("--status")["status"]
    assert set(status) == {"changes"}


def test_the_command_scopes_explore_to_one_view(switch_open):
    out = command("explore", "--view", "spend", "--project", PROJECT)
    assert out["view"] == "spend"
    assert faults.armed("explore", PROJECT, view="spend") is True
    assert faults.armed("explore", PROJECT, view="trends") is False


def test_clear_disarms(switch_open):
    command("changes", "--project", PROJECT)
    command("overview")
    assert command("--clear", "changes") == {"cleared": ["changes"]}
    assert set(faults.status()) == {"overview"}
    assert command("--clear") == {"cleared": ["overview"]}
    assert faults.status() == {}


@pytest.mark.parametrize(
    "args",
    [
        ("overview", "--view", "spend"),
        ("explore", "--view", "everything"),
        ("overview", "--seconds", "601"),
        ("overview", "--seconds", "0"),
        ("overview", "--project", "not-a-project"),
        (),
    ],
    ids=[
        "view_without_explore",
        "unknown_view",
        "over_ten_minutes",
        "no_time",
        "bad_project",
        "no_read",
    ],
)
def test_the_command_refuses_bad_arguments(switch_open, args):
    with pytest.raises(CommandError):
        command(*args)
    assert faults.status() == {}


def test_a_process_local_cache_is_refused_outside_tests(switch_open):
    # The API workers would never see an arming kept in this process.
    switch_open.TESTING = False
    with pytest.raises(CommandError, match="LocMemCache"):
        command("overview")
    assert faults.status() == {}
