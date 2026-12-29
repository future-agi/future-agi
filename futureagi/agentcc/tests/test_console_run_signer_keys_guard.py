"""The commands INSTALLATION.md gives for the Console's run key pass the startup guard.

Application containers run with NO_STARTUP_DB_MUTATIONS=true, where a management
command that is not on the operator list is refused before it starts.
"""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

import pytest

from model_hub.apps import (
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
)

pytestmark = pytest.mark.unit

COMMAND = "agentcc_console_run_signer_keys"
INSTALLATION = Path(__file__).resolve().parents[3] / "INSTALLATION.md"
RUNNING_CONTAINER = {
    "ENV_TYPE": "production",
    "NO_STARTUP_DB_MUTATIONS": "true",
    "SERVICE_TYPE": "standalone",
    "STARTUP_DB_MUTATION_MODE": "disabled",
}


def _set_env(monkeypatch, *layers: dict[str, str]) -> None:
    for layer in layers:
        for name, value in layer.items():
            monkeypatch.setenv(name, value)
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: False)


def _start(monkeypatch, argv: list[str]) -> None:
    """Run the app's startup hook, as manage.py does before the command."""
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr("model_hub.apps.post_migrate.connect", lambda *a, **k: None)
    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()


def _documented_commands() -> list[tuple[dict[str, str], list[str]]]:
    """Each documented command: the settings it passes with -e, and its argv."""
    found = []
    for block in re.findall(r"```bash\n(.*?)```", INSTALLATION.read_text(), re.S):
        for line in re.sub(r"\\\n\s*", " ", block).splitlines():
            if COMMAND not in line:
                continue
            tokens = shlex.split(line)
            env = dict(
                following.split("=", 1)
                for token, following in zip(tokens, tokens[1:], strict=False)
                if token == "-e"
            )
            found.append((env, tokens[tokens.index("manage.py") :]))
    return found


@pytest.mark.parametrize("options", [[], ["-h"], ["--help"]])
def test_the_list_and_the_help_text_run_in_a_running_container(monkeypatch, options):
    _set_env(monkeypatch, RUNNING_CONTAINER)

    _start(monkeypatch, ["manage.py", COMMAND, *options])


@pytest.mark.parametrize(
    "options",
    [
        ["--add"],
        ["--add", "--deployment", "d", "--kid", "k", "--public-key=x"],
        ["--revoke", "--kid", "k"],
        # argparse accepts abbreviations; the guard must not take them for a list.
        ["--ad"],
        ["--rev", "--kid", "k"],
        ["--help", "--add"],
        ["--unknown"],
    ],
)
def test_every_other_form_needs_the_operator_settings(monkeypatch, options):
    argv = ["manage.py", COMMAND, *options]
    _set_env(monkeypatch, RUNNING_CONTAINER)

    assert guarded_management_command(argv) == COMMAND
    assert explicit_management_mutation_authorized(argv) is False
    with pytest.raises(RuntimeError, match="disabled during mutation-free startup"):
        _start(monkeypatch, argv)


def test_the_documented_commands_are_accepted(monkeypatch):
    commands = _documented_commands()
    assert [
        {"--add", "--revoke"}.intersection(argv) or {"list"} for _, argv in commands
    ] == [{"--add"}, {"list"}, {"--revoke"}]

    for env, argv in commands:
        with monkeypatch.context() as patched:
            _set_env(patched, RUNNING_CONTAINER, env)
            _start(patched, argv)
