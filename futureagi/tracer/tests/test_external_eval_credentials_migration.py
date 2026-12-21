"""Tests for ExternalEvalConfig terminal scrubbing and data migration 0154."""

from __future__ import annotations

import importlib
import json
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.apps import apps as django_apps
from django.db import connection

from model_hub.models.evals_metric import EvalTemplate
from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
from tracer.utils import external_eval as external_eval_module

pytestmark = pytest.mark.django_db(transaction=True)

MIGRATION_0154 = importlib.import_module(
    "tracer.migrations.0154_encrypt_and_scrub_external_eval_credentials"
)


def _raw_db_credentials(config_id):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT credentials FROM tracer_external_eval_config WHERE id = %s",
            [str(config_id)],
        )
        raw = cursor.fetchone()[0]
    return json.loads(raw) if isinstance(raw, str) else raw


@pytest.fixture
def eval_template(user):
    return EvalTemplate.objects.create(
        name="ext-cred-migration-tpl",
        organization=user.organization,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Check {{output}}",
            "output": "Pass/Fail",
            "provider": "openai",
        },
    )


def test_external_eval_credentials_encrypted_at_rest_and_cleared_on_completed_and_failed(
    settings, user, workspace, eval_template
):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("utf-8")
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    creds = {
        "langfuse_secret_key": "sk-lf-super-secret-value",
        "langfuse_public_key": "pk-lf-public-value",
        "langfuse_host": "https://cloud.langfuse.example",
        "trace_id": "trace-123",
        "span_id": "span-456",
    }
    cfg_ok = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="langfuse-completed",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(creds),
        status=StatusChoices.PENDING,
    )

    # Raw DB value stores ciphertext, never plaintext Langfuse secret.
    raw_stored = _raw_db_credentials(cfg_ok.id)
    assert raw_stored["langfuse_secret_key"].startswith(ExternalEvalConfig.ENC_PREFIX)
    assert "sk-lf-super-secret-value" not in raw_stored["langfuse_secret_key"]
    assert raw_stored["langfuse_host"] == "https://cloud.langfuse.example"

    # Model reload decrypts via get_decrypted_credentials while still pending.
    reloaded = ExternalEvalConfig.objects.get(id=cfg_ok.id)
    assert (
        reloaded.get_decrypted_credentials()["langfuse_secret_key"]
        == "sk-lf-super-secret-value"
    )

    # COMPLETED clears Langfuse keys while keeping non-secret routing metadata.
    with patch.object(external_eval_module, "_execute_evaluation_on_external_platform"):
        external_eval_module.run_external_eval_config(cfg_ok.id)

    cfg_ok.refresh_from_db()
    assert cfg_ok.status == StatusChoices.COMPLETED
    assert "langfuse_secret_key" not in cfg_ok.credentials
    assert "langfuse_public_key" not in cfg_ok.credentials
    assert cfg_ok.credentials["langfuse_host"] == "https://cloud.langfuse.example"
    assert cfg_ok.credentials["trace_id"] == "trace-123"
    raw_done = _raw_db_credentials(cfg_ok.id)
    assert "langfuse_secret_key" not in raw_done
    assert "langfuse_public_key" not in raw_done

    # FAILED also clears Langfuse keys.
    cfg_fail = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="langfuse-failed",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(creds),
        status=StatusChoices.PENDING,
    )
    with patch.object(
        external_eval_module,
        "_execute_evaluation_on_external_platform",
        side_effect=RuntimeError("boom"),
    ):
        external_eval_module.run_external_eval_config(cfg_fail.id)

    cfg_fail.refresh_from_db()
    assert cfg_fail.status == StatusChoices.FAILED
    assert "langfuse_secret_key" not in cfg_fail.credentials
    assert "langfuse_public_key" not in cfg_fail.credentials
    raw_fail = _raw_db_credentials(cfg_fail.id)
    assert "langfuse_secret_key" not in raw_fail
    assert "langfuse_public_key" not in raw_fail


def test_migration_0154_encrypts_active_and_scrubs_terminal_legacy_plaintext_rows(
    settings, user, workspace, eval_template
):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("utf-8")
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    legacy_creds = {
        "langfuse_secret_key": "sk-lf-legacy-plaintext",
        "langfuse_public_key": "pk-lf-legacy-plaintext",
        "langfuse_host": "https://legacy.langfuse.example",
        "trace_id": "t-legacy",
    }

    pending = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="legacy-pending",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(legacy_creds),
        status=StatusChoices.PENDING,
    )
    completed = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="legacy-completed",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(legacy_creds),
        status=StatusChoices.COMPLETED,
    )
    failed = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="legacy-failed",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(legacy_creds),
        status=StatusChoices.FAILED,
    )

    # Simulate pre-fix plaintext rows directly in PostgreSQL.
    with connection.cursor() as cursor:
        for row_id in (pending.id, completed.id, failed.id):
            cursor.execute(
                "UPDATE tracer_external_eval_config SET credentials = %s WHERE id = %s",
                [json.dumps(legacy_creds), str(row_id)],
            )

    with connection.schema_editor() as schema_editor:
        MIGRATION_0154.encrypt_and_scrub_external_eval_credentials(
            django_apps, schema_editor
        )
        # Verify migration is idempotent when invoked twice.
        MIGRATION_0154.encrypt_and_scrub_external_eval_credentials(
            django_apps, schema_editor
        )

    raw_pending = _raw_db_credentials(pending.id)
    assert raw_pending["langfuse_secret_key"].startswith(ExternalEvalConfig.ENC_PREFIX)
    assert "sk-lf-legacy-plaintext" not in raw_pending["langfuse_secret_key"]
    assert (
        ExternalEvalConfig.objects.get(id=pending.id).get_decrypted_credentials()[
            "langfuse_secret_key"
        ]
        == "sk-lf-legacy-plaintext"
    )

    for terminal in (completed, failed):
        raw_terminal = _raw_db_credentials(terminal.id)
        assert "langfuse_secret_key" not in raw_terminal
        assert "langfuse_public_key" not in raw_terminal
        assert raw_terminal["langfuse_host"] == "https://legacy.langfuse.example"
        assert raw_terminal["trace_id"] == "t-legacy"


@pytest.mark.django_db
def test_migration_0154_skips_active_encryption_when_key_is_ephemeral(
    user, workspace, eval_template, settings
):
    """Local installs without a persistent key must keep active creds readable while scrubbing terminal rows."""
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("utf-8")
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    legacy_creds = {
        "langfuse_secret_key": "sk-lf-local-ephemeral-test",
        "langfuse_public_key": "pk-lf-local-ephemeral-test",
        "langfuse_host": "https://legacy.langfuse.example",
    }
    pending = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="ephemeral-pending",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(legacy_creds),
        status=StatusChoices.PENDING,
    )
    completed = ExternalEvalConfig.objects.create(
        organization=user.organization,
        workspace=workspace,
        eval_template=eval_template,
        name="ephemeral-completed",
        mapping={"output": "hi"},
        platform="langfuse",
        credentials=dict(legacy_creds),
        status=StatusChoices.COMPLETED,
    )
    with connection.cursor() as cursor:
        for row_id in (pending.id, completed.id):
            cursor.execute(
                "UPDATE tracer_external_eval_config SET credentials = %s WHERE id = %s",
                [json.dumps(legacy_creds), str(row_id)],
            )

    # Model save() encrypts, which is refused under an ephemeral key outside
    # explicit local/test mode, so the rows are created first and the flag is
    # set only for the migration step.
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = True
    with connection.schema_editor() as schema_editor:
        MIGRATION_0154.encrypt_and_scrub_external_eval_credentials(
            django_apps, schema_editor
        )
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    raw_pending = _raw_db_credentials(pending.id)
    assert raw_pending["langfuse_secret_key"] == "sk-lf-local-ephemeral-test"
    raw_completed = _raw_db_credentials(completed.id)
    assert "langfuse_secret_key" not in raw_completed
    assert "langfuse_public_key" not in raw_completed
