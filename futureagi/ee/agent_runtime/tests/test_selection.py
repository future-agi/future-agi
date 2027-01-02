from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest

from ee.agent_runtime import selection
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.selection import resolve_engine

ORG = "12345678-1234-5678-1234-56781234abcd"
OTHER = "aaaaaaaa-1234-5678-1234-567812345678"
NOT_INSTALLED = EngineChoice("python_v2", reason="engine_not_installed")


@pytest.fixture(autouse=True)
def untouched_install(settings):
    """The defaults of ``tfc.settings``, whatever this run's environment says. Every
    value is looked at once per process, and each test stands for a new process."""
    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = "python"
    settings.AGENT_ENGINE_ORGS = ""
    settings.AGENT_ENGINE_SECOND_LOOK = False
    settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = ""
    for cached in (selection._engine_name, selection._overrides, selection._installed):
        cached.cache_clear()


@pytest.fixture
def engine(settings, tmp_path):
    """Both engine files, named by the settings."""
    for name in ("node", "engine.mjs"):
        (tmp_path / name).touch()
    settings.OMEGA_ENGINE_NODE = str(tmp_path / "node")
    settings.OMEGA_ENGINE_BUNDLE = str(tmp_path / "engine.mjs")
    return tmp_path


def names(organization=ORG):
    return tuple(resolve_engine(organization, s).name for s in ("chat", "eval"))


def test_an_untouched_install_runs_the_loop_of_today(settings):
    assert resolve_engine(ORG, "chat") == resolve_engine(ORG, "eval") == EngineChoice()


def test_chat_and_evals_have_their_own_default(settings):
    settings.AGENT_ENGINE_CHAT, settings.AGENT_ENGINE_EVAL = "python_v2", "python"
    assert names() == ("python_v2", "python")
    settings.AGENT_ENGINE_CHAT, settings.AGENT_ENGINE_EVAL = "python", "python_v2"
    assert names() == ("python", "python_v2")


def test_an_entry_with_a_surface_wins_over_one_without_and_both_over_the_default(
    settings, engine
):
    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = "python_v2"
    settings.AGENT_ENGINE_ORGS = f" {ORG.upper()} = Omega , {ORG}:EVAL=python,"
    assert names() == ("omega", "python")
    assert names(ORG.upper()) == ("omega", "python")
    assert names(OTHER) == ("python_v2", "python_v2")


def test_the_reason_tells_an_own_entry_from_the_default_of_everyone(settings, engine):
    settings.AGENT_ENGINE_EVAL = "python_v2"
    settings.AGENT_ENGINE_ORGS = f"{ORG}=omega,{OTHER}:chat=python"
    assert resolve_engine(ORG, "eval") == EngineChoice("omega", reason="setting")
    assert resolve_engine(OTHER, "eval") == EngineChoice("python_v2", reason="default")
    assert resolve_engine(OTHER, "chat") == EngineChoice("python", reason="setting")


@pytest.mark.parametrize("organization", [None, "not-an-id", 7])
def test_without_an_organization_the_loop_is_that_of_today(settings, organization):
    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = "python_v2"
    assert names(organization) == ("python", "python")


def test_a_wrong_entry_never_switches_and_is_logged_once_and_the_others_count(
    settings, caplog
):
    settings.AGENT_ENGINE_CHAT = "python_v2"
    wrong = ["not-an-org=omega", f"{ORG}:wat=omega", f"{ORG}:=omega", f"{ORG}=omegaa"]
    settings.AGENT_ENGINE_ORGS = ",".join([*wrong, f"{OTHER}=python"])

    for _ in range(3):
        assert names() == ("python", "python")
        assert names(OTHER) == ("python", "python")

    logged = [record.getMessage() for record in caplog.records]
    assert len(logged) == len(wrong)
    for entry, line in zip(wrong, logged, strict=True):
        assert entry.removeprefix(f"{ORG}=") in line


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        (f"{ORG}=pyton", ("python", "python")),
        (f"{ORG}:eval=pyton", ("python_v2", "python")),
        (f"{ORG}:evals=python", ("python", "python")),
        # A right entry of the same organization still counts, before or after it.
        (f"{ORG}:evals=python,{ORG}=omega", ("python_v2", "python_v2")),
        (f"{ORG}:chat=python_v2,{ORG}:evals=python", ("python_v2", "python")),
        # Nobody can be meant by it.
        ("not-an-org=pyton", ("python_v2", "python_v2")),
    ],
)
def test_a_typing_error_never_leaves_an_exempted_organization_on_v2(
    settings, entries, expected
):
    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = "python_v2"
    settings.AGENT_ENGINE_ORGS = entries
    assert names() == expected


def test_a_wrong_default_is_python_and_logged_once(settings, caplog):
    settings.AGENT_ENGINE_CHAT = "omegaa"
    for _ in range(3):
        assert resolve_engine(ORG, "chat") == EngineChoice()
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


def test_the_second_look_is_for_judges_on_omega_only(settings, engine):
    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = "omega"
    assert resolve_engine(ORG, "eval").profile == "v2"
    settings.AGENT_ENGINE_SECOND_LOOK = True
    assert resolve_engine(ORG, "eval").profile == "v2+look"
    assert resolve_engine(ORG, "chat").profile == "v2"
    settings.AGENT_ENGINE_EVAL = "python_v2"
    assert resolve_engine(ORG, "eval").profile == "v2"


@pytest.mark.parametrize("missing", ["OMEGA_ENGINE_NODE", "OMEGA_ENGINE_BUNDLE"])
@pytest.mark.parametrize("value", ["", "/nowhere/file", "folder"])
def test_omega_needs_both_files_and_only_the_settings_name_them(
    settings, engine, monkeypatch, missing, value
):
    settings.AGENT_ENGINE_EVAL = "omega"
    settings.AGENT_ENGINE_SECOND_LOOK = True
    assert resolve_engine(ORG, "eval").name == "omega"
    # The process that starts the engine does not read the environment either.
    monkeypatch.setenv(missing, getattr(settings, missing))
    setattr(settings, missing, str(engine) if value == "folder" else value)
    assert resolve_engine(ORG, "eval") == NOT_INSTALLED


@pytest.mark.parametrize("why", ["not readable", "not a possible name"])
def test_files_that_cannot_be_looked_at_are_not_installed(
    settings, engine, caplog, why
):
    settings.AGENT_ENGINE_EVAL = "omega"
    if why == "not a possible name":
        settings.OMEGA_ENGINE_NODE = "/" + "n" * 5000
    elif os.geteuid() == 0:
        pytest.skip("root can read every folder")
    else:
        engine.chmod(0)
    try:
        for _ in range(3):
            assert resolve_engine(ORG, "eval") == NOT_INSTALLED
    finally:
        engine.chmod(0o700)
    assert len(caplog.records) == 1


def test_the_files_are_checked_once_per_value(settings, engine, monkeypatch):
    settings.AGENT_ENGINE_EVAL = "omega"
    checked, isfile = [], os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: checked.append(p) or isfile(p))

    for _ in range(100):
        assert resolve_engine(ORG, "eval").name == "omega"
    assert checked == [settings.OMEGA_ENGINE_NODE, settings.OMEGA_ENGINE_BUNDLE]

    settings.OMEGA_ENGINE_BUNDLE = "/nowhere/engine.mjs"
    assert resolve_engine(ORG, "eval") == NOT_INSTALLED


@pytest.mark.parametrize("configured", [True, False])
def test_it_works_without_the_falcon_app(configured):
    """Evals ask on installs that do not have it. A new process, no app loaded."""
    script = f"""
import sys
from django.conf import settings
if {configured}:
    settings.configure(AGENT_ENGINE_EVAL="python_v2")
from ee.agent_runtime.selection import resolve_engine
print(resolve_engine("{ORG}", "eval").name)
print([name for name in sys.modules if name.startswith("ee.falcon_ai")])
"""
    environment = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    done = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split("\n")[:2] == [
        "python_v2" if configured else "python",
        "[]",
    ]
