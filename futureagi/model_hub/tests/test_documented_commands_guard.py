"""The management commands our guides name pass the startup guard.

Application containers run with NO_STARTUP_DB_MUTATIONS=true. There a command
that is on neither list of model_hub.apps is refused, also with the operator
settings, so a guide that names one cannot be followed.
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

import pytest
from django.core.management import get_commands

from model_hub.apps import (
    LOCAL_DEVELOPER_COMMANDS,
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    ModelHubConfig,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
GUIDES = (
    "*.md",
    ".env.example",
    "deploy/env-reference.toml",
    "deploy/**/*.md",
    "docs/**/*.md",
    "futureagi/**/*.md",
    "services/**/*.md",
)
NOT_OURS = {"node_modules", ".venv", "venv"}
# Named in a guide, but not as something to run on an installation.
NOT_FOR_AN_INSTALLATION = {
    "clearsessions",  # the settings reference says what it does not do
    "test",  # Django's test runner, in the developer's README
}
RUNNING_CONTAINER = {
    "ENV_TYPE": "production",
    "NO_STARTUP_DB_MUTATIONS": "true",
    "SERVICE_TYPE": "standalone",
    "STARTUP_DB_MUTATION_MODE": "disabled",
}
OPERATOR = {
    "NO_STARTUP_DB_MUTATIONS": "false",
    "SERVICE_TYPE": "bootstrap",
    "STARTUP_DB_MUTATION_MODE": "operator",
}
SOME_ID = "6f1c2a4e-1b2c-4d5e-8f90-123456789abc"
MCP = "agentcc_mcp_migrate_secrets"
EVIDENCE = "prepare_feed_escalation_evidence"


def _start(monkeypatch, *argv: str, **settings: str) -> None:
    """Run the app's startup hook, as manage.py does before the command."""
    for name, value in {**RUNNING_CONTAINER, **settings}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: False)
    monkeypatch.setattr("model_hub.apps.post_migrate.connect", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["manage.py", *argv])
    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()


def test_no_guide_names_a_command_that_is_always_refused():
    known = set(get_commands())
    named = defaultdict(set)
    for pattern in GUIDES:
        for guide in ROOT.glob(pattern):
            if NOT_OURS.intersection(guide.parts):
                continue
            text = guide.read_text(encoding="utf-8")
            for command in re.findall(r"manage\.py +([a-z][a-z0-9_]*)", text):
                if command in known:
                    named[command].add(str(guide.relative_to(ROOT)))
    assert {MCP, EVIDENCE, "agentcc_siem_deliver"} <= set(named)  # the guides are read

    allowed = (
        STARTUP_SAFE_MANAGEMENT_COMMANDS
        | OPERATOR_STARTUP_MUTATION_COMMANDS
        | LOCAL_DEVELOPER_COMMANDS
        | NOT_FOR_AN_INSTALLATION
    )
    refused = {
        command: sorted(guides)
        for command, guides in named.items()
        if command not in allowed
    }
    assert refused == {}


@pytest.mark.parametrize(
    "argv",
    [
        ["check_temporal_health"],
        ["check_temporal_health", "--heartbeat-url", "https://example.com/ping"],
        [EVIDENCE, "--help"],
        ["retention_report"],
        ["retention_report", "--json"],
        [MCP],
        [MCP, "--help"],
        [MCP, "--check"],
        [MCP, "--check", "--org", SOME_ID],
        [MCP, "--servers-before", "2026-01-31T00:00:00Z"],
        [MCP, "--remove-kept"],
    ],
    ids=" ".join,
)
def test_what_only_reads_runs_in_a_running_container(monkeypatch, argv):
    _start(monkeypatch, *argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["agentcc_siem_deliver"],
        ["backfill_default_workspace_access"],
        ["backfill_default_workspace_access", "--apply", "--backup-file", "seats.json"],
        ["encrypt_monitor_webhooks"],
        [EVIDENCE, "--workspace-id", SOME_ID],
        [MCP, "--apply"],
        [MCP, "--remove-kept", "--apply"],
        # argparse accepts abbreviations; the guard must not take them for a check.
        [MCP, "--ap"],
        [MCP, "--check", "--unknown"],
        [MCP, "--servers-before", "--apply"],
        [MCP, "--org", "--apply"],
    ],
    ids=" ".join,
)
def test_what_writes_needs_the_operator_settings(monkeypatch, argv):
    with pytest.raises(RuntimeError, match="disabled during mutation-free startup"):
        _start(monkeypatch, *argv)

    _start(monkeypatch, *argv, **OPERATOR)
