"""The app starts every management command the documents tell a person to run.

``ModelHubConfig.ready()`` refuses a command that neither list in
``model_hub.apps`` names, and an operator command outside the one-shot operator
process. So a documented command has to be on a list, and a document that shows an
operator command has to name the settings that let it run.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
# Most files under docs/ do not start this suite (BACKEND_FREE in ci_scope.py), so
# the commands they name are listed in COMMANDS_OF_THE_DOCS_FOLDER instead.
DOCUMENTS = [
    REPO_ROOT / "INSTALLATION.md",
    REPO_ROOT / "docs" / "ops" / "guardrail-credential-blob-check.md",
    *sorted((REPO_ROOT / "deploy").rglob("*.md")),
    # Present in enterprise checkouts only.
    *sorted((REPO_ROOT / "futureagi" / "ee" / "cloud").glob("*.md")),
]
# ``manage.py <command> <options>``, also as a JSON list or wrapped after manage.py.
DOCUMENTED = re.compile(r"manage\.py(?:\",)?\s+\"?([a-z][a-z0-9_]+)([^`\n]*)")
# The chart README describes these two; its Jobs run them, not a person.
RUN_BY_A_HELM_JOB = {"bootstrap_install", "reconcile_oss_upgrade_data"}
COMMANDS_OF_THE_DOCS_FOLDER = {
    "agentcc_mcp_migrate_secrets",
    "agentcc_siem_deliver",
    "ch25_apply_schema",
    "cutover_attachment_media_sessions",
    "encrypt_provider_credentials",
    "migrate",
    "prepare_feed_escalation_evidence",
    "provision_sql_reader",
    "provision_sql_service",
    "purge_sql_results",
    "reconcile_oss_upgrade_data",
    "register_temporal_schedules",
    "rl_billing_preflight",
    "seal_org_api_keys",
}

OPERATOR = {"SERVICE_TYPE": "bootstrap", "STARTUP_DB_MUTATION_MODE": "operator"}
SHELL = {"NO_STARTUP_DB_MUTATIONS": "false", "ALLOW_OPERATOR_SHELL": "true"}
CHECKOUT = {"NO_STARTUP_DB_MUTATIONS": "false"}


@pytest.fixture(autouse=True)
def _ordinary_backend(monkeypatch):
    """A self-hosted production backend: hosted and mutation-free."""
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: False)
    monkeypatch.delenv("ALLOW_OPERATOR_SHELL", raising=False)
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    monkeypatch.setenv("SERVICE_TYPE", "backend")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "disabled")


def _documented_commands():
    for path in DOCUMENTS:
        text = path.read_text(encoding="utf-8")
        for match in DOCUMENTED.finditer(text):
            options = match[2].partition("#")[0].split()
            yield path, text, ["manage.py", match[1], *options]


def _starts(monkeypatch, argv: list[str], text: str) -> bool:
    """Whether the app admits ``argv`` with the settings its document names."""
    if guarded_management_command(argv) is None:
        return True
    settings = {"shell": SHELL, "makemigrations": CHECKOUT}.get(argv[1], OPERATOR)
    if not all(f"{name}={value}" in text for name, value in settings.items()):
        return False
    with monkeypatch.context() as patched:
        for name, value in settings.items():
            patched.setenv(name, value)
        if argv[1] == "makemigrations":
            # Only a developer's checkout may write migration files.
            patched.setenv("ENV_TYPE", "local")
        return explicit_management_mutation_authorized(argv)


def test_every_documented_command_starts_with_the_settings_its_document_names(
    monkeypatch,
):
    seen = set()
    refused = []
    for path, text, argv in _documented_commands():
        seen.add(argv[1])
        if path.match("helm/futureagi/README.md") and argv[1] in RUN_BY_A_HELM_JOB:
            continue
        if not _starts(monkeypatch, argv, text):
            refused.append(f"{path.relative_to(REPO_ROOT)}: {' '.join(argv)}")

    assert refused == []
    # The pattern still finds the plain, wrapped and JSON-list spellings.
    assert {
        "admin_staff_without_authenticator",
        "create_user",
        "migrate",
    } <= seen


def test_every_command_of_the_docs_folder_is_on_a_list():
    known = STARTUP_SAFE_MANAGEMENT_COMMANDS | OPERATOR_STARTUP_MUTATION_COMMANDS

    assert COMMANDS_OF_THE_DOCS_FOLDER <= known


@pytest.mark.parametrize(
    "argv",
    [
        # The upgrade notes: before the migrations on a mirrored install.
        ["scrub_call_metadata_keys"],
        ["scrub_call_metadata_keys", "--dry-run"],
        # docs/gateway/release-notes.md, docs/gateway/siem-export.md
        ["agentcc_mcp_migrate_secrets", "--check"],
        ["agentcc_mcp_migrate_secrets", "--apply"],
        ["agentcc_siem_deliver"],
        # deploy/helm/futureagi/UPGRADING.md, docs/error-feed/escalation.md
        ["encrypt_monitor_webhooks"],
        ["prepare_feed_escalation_evidence", "--help"],
        ["agentcc_check_key_org", "--fix"],
    ],
)
def test_a_writing_command_starts_only_in_the_operator_one_shot(monkeypatch, argv):
    assert argv[0] in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert argv[0] not in STARTUP_SAFE_MANAGEMENT_COMMANDS
    monkeypatch.setattr(sys, "argv", ["manage.py", *argv])
    config = ModelHubConfig("model_hub", sys.modules["model_hub"])

    with pytest.raises(RuntimeError, match=f"^{argv[0]} is disabled"):
        config.ready()

    for name, value in OPERATOR.items():
        monkeypatch.setenv(name, value)
    config.ready()


@pytest.mark.parametrize(
    "argv",
    [
        ["agentcc_check_catalog_refs"],
        ["agentcc_check_catalog_refs", "--counts-only"],
        ["agentcc_check_key_org"],
        ["agentcc_check_key_org", "--org", "00000000-0000-0000-0000-000000000001"],
    ],
)
def test_a_read_only_gateway_check_starts_in_an_ordinary_backend(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["manage.py", *argv])

    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()


@pytest.mark.parametrize(
    "options", [["--fi"], ["--org", "x", "--fix"], ["--org=x"], ["--org", "--fix"]]
)
def test_the_key_check_refuses_every_form_that_could_repair(options):
    argv = ["manage.py", "agentcc_check_key_org", *options]

    assert guarded_management_command(argv) == "agentcc_check_key_org"
