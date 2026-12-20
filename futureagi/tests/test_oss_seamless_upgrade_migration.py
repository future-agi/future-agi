"""Pre-upgrade -> Upgrade -> Post-upgrade verification suite for OSS & Cloud/Helm.

Proves that existing OSS/Cloud user data (Datasets, Experiments, Evals, Prompts,
Alert Monitors, Guardrails) migrates automatically, non-destructively, and
idempotently on upgrade across both Standalone (bin/install / bootstrap.py)
and Kubernetes/Helm rolling deploys (bootstrap_install).
"""

from __future__ import annotations

import contextlib
import io
import json
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.db import connection
from django.test import Client

from accounts.models.organization import Organization
from agentcc.models import AgentccGuardrailPolicy
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evaluation import EvalTemplate
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.management.commands.reconcile_oss_upgrade_data import (
    default_reconcile_phase,
    reconcile_monitor_delivery_credentials,
)
from tracer.models.monitor import UserAlertMonitor

REPO_ROOT = Path(__file__).resolve().parents[2]
HELM_BOOTSTRAP_JOB = (
    REPO_ROOT / "deploy" / "helm" / "futureagi" / "templates" / "bootstrap" / "job.yaml"
)
HELM_POST_UPGRADE_JOB = (
    REPO_ROOT / "deploy" / "helm" / "futureagi" / "templates" / "post-upgrade-job.yaml"
)
STANDALONE_RUN_BOOTSTRAP = REPO_ROOT / "deploy" / "standalone" / "bin" / "run-bootstrap"


@pytest.mark.django_db
def test_legacy_datasets_experiments_evals_prompts_guardrails_auto_migrate_idempotently():
    """Seed realistic pre-upgrade OSS user rows, run unattended reconcile twice, verify preservation."""
    org = Organization.objects.create(name=f"OSS Upgrade Org {uuid.uuid4().hex[:8]}")

    # 1. Legacy v1 Dataset (workspace=None, NULL JSON configs, dangling column_order UUID)
    dataset = Dataset.objects.create(
        name="Legacy Customer Support Dataset", organization=org
    )
    col_input = Column.objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    col_score = Column.objects.create(
        name="groundedness",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(
        column=col_input,
        row=row,
        dataset=dataset,
        value="How do I reset my password?",
    )
    Cell.objects.create(
        column=col_score,
        row=row,
        dataset=dataset,
        value="0.94",
        value_infos=json.dumps({"reason": "grounded in docs"}),
    )
    dangling_col_id = str(uuid.uuid4())
    Dataset._base_manager.filter(pk=dataset.pk).update(
        dataset_config=None,
        column_config=None,
        eval_reasons=None,
        column_order=[str(col_input.id), dangling_col_id, str(col_score.id)],
    )

    # 2. Legacy v1 ExperimentsTable & ExperimentDatasetTable (legacy prompt configs, no snapshot_dataset)
    legacy_exp = ExperimentsTable.objects.create(
        name="Legacy Exp v1",
        dataset=dataset,
        prompt_config=[],
    )
    exp_ds = ExperimentDatasetTable.objects.create(
        name="Legacy Exp Dataset Run",
        legacy_prompt_config={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )

    # 3. Legacy EvalTemplates with blank eval_type (pre-0077 shape)
    eval_llm = EvalTemplate.objects.create(
        name=f"Legacy Groundedness {uuid.uuid4().hex[:6]}",
        config={"eval_type_id": "CustomPromptEvaluator", "prompt": "Score grounding"},
        organization=org,
    )
    eval_agent = EvalTemplate.objects.create(
        name=f"Legacy Agent Judge {uuid.uuid4().hex[:6]}",
        config={"eval_type_id": "AgentEvaluator", "rule_prompt": "Check steps"},
        organization=org,
    )
    EvalTemplate._base_manager.filter(pk__in=[eval_llm.pk, eval_agent.pk]).update(
        eval_type=""
    )

    # 4. Legacy PromptTemplate (workspace=None) + PromptVersion
    prompt_tpl = PromptTemplate.objects.create(
        name=f"legacy-support-prompt-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=None,
    )
    prompt_ver = PromptVersion.objects.create(
        original_template=prompt_tpl,
        template_version="v1",
    )

    # 3b. EvalTemplate rows matching 0077_add_eval_type rules (PiiDetection=code, unknown=llm, agent tag=agent)
    eval_pii = EvalTemplate.objects.create(
        name=f"Legacy PII {uuid.uuid4().hex[:6]}",
        config={"eval_type_id": "PiiDetection"},
        organization=org,
    )
    eval_unknown = EvalTemplate.objects.create(
        name=f"Legacy Unknown {uuid.uuid4().hex[:6]}",
        config={"eval_type_id": "UnrecognizedCustomMetric"},
        organization=org,
    )
    eval_agent_tag = EvalTemplate.objects.create(
        name=f"Legacy Agent Tag {uuid.uuid4().hex[:6]}",
        config={"eval_type_id": "CustomPromptEvaluator"},
        eval_tags=["agent"],
        organization=org,
    )
    EvalTemplate._base_manager.filter(
        pk__in=[eval_pii.pk, eval_unknown.pk, eval_agent_tag.pk]
    ).update(eval_type="")

    # 5. Live Guardrails: __ui_guardrails__ holds org partner guardrail secrets (MUST be preserved)
    from integrations.services.credentials import CredentialManager

    live_secret_blob = CredentialManager.encrypt(
        {"partner-check": {"api_key": "live-partner-guardrail-key"}}
    )
    ui_guardrail = AgentccGuardrailPolicy.objects.create(
        organization=org,
        name="__ui_guardrails__",
        encrypted_check_configs=live_secret_blob,
    )
    custom_guardrail = AgentccGuardrailPolicy.objects.create(
        organization=org,
        name="custom-pii-policy",
        encrypted_check_configs=b"keep-user-policy-blob",
    )

    # Run unattended upgrade reconciliation (Run #1)
    from io import StringIO

    out1 = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="all", stdout=out1)
    summary1 = json.loads(out1.getvalue())

    assert summary1["datasets"]["null_json_normalized"] >= 3
    assert summary1["datasets"]["column_order_pruned"] >= 1
    assert summary1["experiments"]["legacy_experiments_normalized"] == 0
    assert summary1["experiments"]["experiment_dataset_tables_normalized"] == 0
    assert summary1["evals"]["eval_templates_normalized"] >= 5
    assert "guardrails" not in summary1

    # Verify 100% of user data preserved and normalized cleanly
    dataset.refresh_from_db()
    assert dataset.dataset_config == {}
    assert dataset.column_config == {}
    assert dataset.eval_reasons == []
    assert dataset.column_order == [str(col_input.id), str(col_score.id)]
    dataset.save()  # must pass full_clean() without ValidationError

    cells = list(
        Cell.objects.filter(dataset=dataset, deleted=False)
        .order_by("column__name")
        .values_list("column__name", "value")
    )
    assert cells == [
        ("groundedness", "0.94"),
        ("input", "How do I reset my password?"),
    ]

    legacy_exp.refresh_from_db()
    assert legacy_exp.prompt_config == []
    exp_ds.refresh_from_db()
    assert exp_ds.legacy_prompt_config == {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
    }

    eval_llm.refresh_from_db()
    eval_agent.refresh_from_db()
    eval_pii.refresh_from_db()
    eval_unknown.refresh_from_db()
    eval_agent_tag.refresh_from_db()
    assert eval_llm.eval_type == "llm"
    assert eval_agent.eval_type == "agent"
    assert eval_pii.eval_type == "code"
    assert eval_unknown.eval_type == "llm"
    assert eval_agent_tag.eval_type == "agent"

    prompt_tpl.refresh_from_db()
    prompt_ver.refresh_from_db()
    assert prompt_tpl.workspace is None
    assert prompt_ver.template_version == "v1"
    assert PromptLabel.objects.filter(name="Production").exists()

    # Live guardrail secrets must be preserved byte-for-byte across migrate/reconcile
    ui_guardrail.refresh_from_db()
    custom_guardrail.refresh_from_db()
    assert bytes(ui_guardrail.encrypted_check_configs) == live_secret_blob
    assert CredentialManager.decrypt(bytes(ui_guardrail.encrypted_check_configs)) == {
        "partner-check": {"api_key": "live-partner-guardrail-key"}
    }
    assert bytes(custom_guardrail.encrypted_check_configs) == b"keep-user-policy-blob"

    # Run unattended upgrade reconciliation a second time (strict idempotency check)
    out2 = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="all", stdout=out2)
    summary2 = json.loads(out2.getvalue())

    assert summary2["datasets"] == {"null_json_normalized": 0, "column_order_pruned": 0}
    assert summary2["experiments"] == {
        "legacy_experiments_normalized": 0,
        "experiment_dataset_tables_normalized": 0,
    }
    assert summary2["evals"] == {"eval_templates_normalized": 0}
    assert summary2["prompts"]["default_labels_created"] == 0
    assert "guardrails" not in summary2

    ui_guardrail.refresh_from_db()
    assert bytes(ui_guardrail.encrypted_check_configs) == live_secret_blob


@pytest.mark.django_db
def test_monitor_delivery_credential_backfill_expand_contract_and_idempotency():
    """Verify expand-phase keeps old pods working and post-rollout/standalone encrypts 100% of plaintext rows."""
    org = Organization.objects.create(name=f"Alert Upgrade Org {uuid.uuid4().hex[:8]}")
    fernet = Fernet(Fernet.generate_key())
    prefix = "enc:v1:"

    def fake_encrypt(val: str) -> str:
        if val.startswith(prefix):
            return val
        return prefix + fernet.encrypt(json.dumps({"v": val}).encode()).decode("ascii")

    def fake_decrypt(val: str) -> str:
        assert val.startswith(prefix)
        payload = json.loads(
            fernet.decrypt(val[len(prefix) :].encode("ascii")).decode()
        )
        return payload["v"]

    m_plain = UserAlertMonitor.objects.create(
        name="Plaintext Legacy Monitor",
        metric_type="error_rate",
        organization=org,
        threshold_operator="greater_than",
    )
    # Current ORM writes encrypt both fields; seed the pre-upgrade values directly.
    table = connection.ops.quote_name(UserAlertMonitor._meta.db_table)
    pk_col = connection.ops.quote_name(UserAlertMonitor._meta.pk.column)
    with connection.cursor() as cur:
        cur.execute(
            f"UPDATE {table} SET slack_webhook_url = %s, webhook_url = %s "
            f"WHERE {pk_col} = %s",
            [
                "https://hooks.slack.com/services/T000/B000/legacy",
                "https://alerts.example.invalid/hook/legacy",
                m_plain.pk,
            ],
        )
    m_empty = UserAlertMonitor.objects.create(
        name="Empty Delivery Monitor",
        metric_type="latency",
        organization=org,
        threshold_operator="greater_than",
        slack_webhook_url=None,
        webhook_url="",
    )
    already_cipher = fake_encrypt("https://hooks.slack.com/services/T000/B000/already")
    m_already = UserAlertMonitor.objects.create(
        name="Already Encrypted Monitor",
        metric_type="cost",
        organization=org,
        threshold_operator="greater_than",
        slack_webhook_url=already_cipher,
        webhook_url=None,
    )

    # Expand-phase (Helm rolling pre-upgrade) must NOT touch monitor encryption
    assert (
        default_reconcile_phase(
            {"ENV_TYPE": "production", "STARTUP_DB_MUTATION_MODE": "operator"}
        )
        == "expand"
    )
    assert (
        default_reconcile_phase(
            {
                "ENV_TYPE": "local",
                "STARTUP_DB_MUTATION_MODE": "operator",
                "SERVICE_TYPE": "bootstrap",
            }
        )
        == "expand"
    )
    assert (
        default_reconcile_phase(
            {"ENV_TYPE": "local", "STARTUP_DB_MUTATION_MODE": "operator"}
        )
        == "all"
    )
    assert default_reconcile_phase({"ENV_TYPE": "local"}) == "all"

    from io import StringIO

    out_expand = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="expand", stdout=out_expand)
    assert "monitors" not in json.loads(out_expand.getvalue())

    # Post-rollout / Standalone backfill encrypts all plaintext rows atomically and leaves 0 leftovers
    res1 = reconcile_monitor_delivery_credentials(
        encrypt_fn=fake_encrypt, prefix=prefix
    )
    assert res1 == {"monitor_rows_encrypted": 1, "status": "encrypted"}

    with connection.cursor() as cur:
        cur.execute(
            f"SELECT {pk_col}, slack_webhook_url, webhook_url FROM {table} "
            f"WHERE {pk_col} IN (%s, %s, %s)",
            [m_plain.pk, m_empty.pk, m_already.pk],
        )
        raw_by_pk = {row[0]: (row[1], row[2]) for row in cur.fetchall()}

    plain_slack, plain_hook = raw_by_pk[m_plain.pk]
    assert plain_slack.startswith(prefix)
    assert plain_hook.startswith(prefix)
    assert (
        fake_decrypt(plain_slack) == "https://hooks.slack.com/services/T000/B000/legacy"
    )
    assert fake_decrypt(plain_hook) == "https://alerts.example.invalid/hook/legacy"

    assert raw_by_pk[m_empty.pk] == (None, "")
    assert raw_by_pk[m_already.pk] == (already_cipher, None)

    # 2nd run must be a strict no-op (0 double-encryption)
    res2 = reconcile_monitor_delivery_credentials(
        encrypt_fn=fake_encrypt, prefix=prefix
    )
    assert res2 == {"monitor_rows_encrypted": 0, "status": "clean"}


@pytest.mark.django_db
def test_helm_rolling_upgrade_contract_and_post_upgrade_health():
    """Verify Helm pre-upgrade, post-upgrade, Standalone phase, operator auth, and /health/ 200."""
    assert "reconcile_oss_upgrade_data" in OPERATOR_STARTUP_MUTATION_COMMANDS

    job_yaml = HELM_BOOTSTRAP_JOB.read_text()
    assert "pre-upgrade" in job_yaml
    assert '"NO_STARTUP_DB_MUTATIONS" "false"' in job_yaml
    assert '"STARTUP_DB_MUTATION_MODE" "operator"' in job_yaml
    assert '"SERVICE_TYPE" "bootstrap"' in job_yaml
    assert "bootstrap_install" in job_yaml

    post_yaml = HELM_POST_UPGRADE_JOB.read_text()
    assert "post-upgrade" in post_yaml
    assert "argocd.argoproj.io/hook: PostSync" in post_yaml
    assert 'argocd.argoproj.io/sync-wave: "1"' in post_yaml
    assert '"NO_STARTUP_DB_MUTATIONS" "false"' in post_yaml
    assert '"STARTUP_DB_MUTATION_MODE" "operator"' in post_yaml
    assert '"SERVICE_TYPE" "bootstrap"' in post_yaml
    assert "reconcile_oss_upgrade_data" in post_yaml
    assert "post-rollout" in post_yaml
    assert "seal_org_api_keys --status --check" in post_yaml

    run_bootstrap = STANDALONE_RUN_BOOTSTRAP.read_text()
    assert "FI_UPGRADE_RECONCILE_PHASE" in run_bootstrap
    assert "all" in run_bootstrap

    client = Client()
    resp = client.get("/health/")
    assert resp.status_code == 200


@pytest.mark.django_db
def test_reconcile_monitor_delivery_keys_and_no_key_fail_closed(monkeypatch, settings):
    """Verify INTEGRATION_ENCRYPTION_KEYS works for post-rollout and missing keys skip cleanly."""
    from io import StringIO

    from tfc.management.commands.reconcile_oss_upgrade_data import (
        _is_ephemeral_integration_key,
    )

    # 1. INTEGRATION_ENCRYPTION_KEYS without INTEGRATION_ENCRYPTION_KEY is persistent, not ephemeral.
    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv(
        "INTEGRATION_ENCRYPTION_KEYS", Fernet.generate_key().decode("ascii")
    )
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = None
    settings.TESTING = False
    settings.INTEGRATION_ENCRYPTION_KEY = ""
    settings.INTEGRATION_ENCRYPTION_KEYS = ""
    assert _is_ephemeral_integration_key() is False

    # Restore TESTING=True and seed a plaintext UserAlertMonitor row.
    settings.TESTING = True
    org = Organization.objects.create(name=f"Monitor Key Org {uuid.uuid4().hex[:8]}")
    monitor = UserAlertMonitor.objects.create(
        name="Keyed Backfill Monitor",
        metric_type="latency",
        organization=org,
        threshold_operator="greater_than",
    )
    table = connection.ops.quote_name(UserAlertMonitor._meta.db_table)
    pk_col = connection.ops.quote_name(UserAlertMonitor._meta.pk.column)
    with connection.cursor() as cur:
        cur.execute(
            f"UPDATE {table} SET slack_webhook_url = %s WHERE {pk_col} = %s",
            ["https://hooks.slack.com/services/T222/B333/plain", monitor.pk],
        )

    # 2. Missing key must fail closed with skipped_no_key rather than reporting encrypted.
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    settings.INTEGRATION_ENCRYPTION_KEY = ""
    settings.INTEGRATION_ENCRYPTION_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
    no_key_res = reconcile_monitor_delivery_credentials()
    assert no_key_res["status"] == "skipped_no_key"
    assert no_key_res["monitor_rows_encrypted"] == 0
    assert no_key_res["pending_plaintext_rows"] >= 1

    # 3. With INTEGRATION_ENCRYPTION_KEYS set, phase="post-rollout" encrypts plaintext rows idempotently.
    key = Fernet.generate_key().decode("ascii")
    settings.INTEGRATION_ENCRYPTION_KEYS = key
    out = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="post-rollout", stdout=out)
    parsed = json.loads(out.getvalue())
    assert parsed["monitors"]["status"] == "encrypted"
    assert parsed["monitors"]["monitor_rows_encrypted"] >= 1

    with connection.cursor() as cur:
        cur.execute(
            f"SELECT slack_webhook_url FROM {table} WHERE {pk_col} = %s",
            [monitor.pk],
        )
        stored_val = cur.fetchone()[0]
    assert stored_val.startswith("enc:v1:")
    assert (
        Fernet(key.encode("ascii")).decrypt(
            stored_val[len("enc:v1:") :].encode("ascii")
        )
        == b"https://hooks.slack.com/services/T222/B333/plain"
    )


@pytest.mark.django_db
def test_monitor_post_migrate_respects_expand_phase_and_ephemeral_key(
    monkeypatch, settings
):
    """Verify tracer post_migrate never breaks rolling deploys or bricks local ephemeral installs."""
    from tracer.apps import _encrypt_monitor_webhooks_after_migrate
    from tracer.models.monitor import backfill_encrypted_monitor_webhooks

    org = Organization.objects.create(name=f"Monitor Guard Org {uuid.uuid4().hex[:8]}")
    monitor = UserAlertMonitor.objects.create(
        name="Plaintext Guard Monitor",
        metric_type="cost",
        organization=org,
        threshold_operator="greater_than",
    )
    table = connection.ops.quote_name(UserAlertMonitor._meta.db_table)
    pk_col = connection.ops.quote_name(UserAlertMonitor._meta.pk.column)
    with connection.cursor() as cur:
        cur.execute(
            f"UPDATE {table} SET slack_webhook_url = %s WHERE {pk_col} = %s",
            ["https://hooks.slack.com/services/T111/B222/legacy", monitor.pk],
        )

    # 1. Rolling pre-upgrade (expand) must leave plaintext webhooks untouched for old pods.
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")
    monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    _encrypt_monitor_webhooks_after_migrate(sender=None)
    with connection.cursor() as cur:
        cur.execute(
            f"SELECT slack_webhook_url FROM {table} WHERE {pk_col} = %s",
            [monitor.pk],
        )
        assert cur.fetchone()[0] == "https://hooks.slack.com/services/T111/B222/legacy"

    # 2. Ephemeral local key must skip encryption so credentials stay readable across restarts.
    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.delenv("SERVICE_TYPE", raising=False)
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = True
    assert backfill_encrypted_monitor_webhooks() == 0
    with connection.cursor() as cur:
        cur.execute(
            f"SELECT slack_webhook_url FROM {table} WHERE {pk_col} = %s",
            [monitor.pk],
        )
        assert cur.fetchone()[0] == "https://hooks.slack.com/services/T111/B222/legacy"


@pytest.mark.django_db
def test_migrate_and_reconcile_preserve_ui_guardrail_secrets_for_config_push():
    """Guardrail secrets survive repeated post_migrate and reconcile_oss_upgrade_data runs."""
    from io import StringIO

    from agentcc.services.config_push import _inject_guardrail_credentials
    from integrations.services.credentials import CredentialManager
    from model_hub.apps import _seed_prompt_labels_after_migrate

    org = Organization.objects.create(name=f"Guardrail Keep Org {uuid.uuid4().hex[:8]}")
    blob = CredentialManager.encrypt(
        {"external_partner": {"api_key": "partner-secret-xyz"}}
    )
    policy = AgentccGuardrailPolicy.objects.create(
        organization=org,
        name="__ui_guardrails__",
        checks=[
            {
                "name": "external_partner",
                "config": {"api_key": "__encrypted__"},
            }
        ],
        encrypted_check_configs=blob,
    )

    for _ in range(2):
        _seed_prompt_labels_after_migrate(sender=None)
        buf = StringIO()
        call_command("reconcile_oss_upgrade_data", phase="expand", stdout=buf)
        assert "guardrails" not in json.loads(buf.getvalue())

    policy.refresh_from_db()
    assert bytes(policy.encrypted_check_configs) == blob

    checks = {
        "external_partner": {
            "_policy": str(policy.id),
            "config": {"api_key": "__encrypted__"},
        }
    }
    _inject_guardrail_credentials(checks, org.id)
    assert checks["external_partner"]["config"]["api_key"] == "partner-secret-xyz"


@pytest.mark.django_db
def test_failed_oss_upgrade_data_reconcile_retries_and_preserves_guardrail_secrets(
    monkeypatch,
):
    """Transient DatabaseError during oss_upgrade_data_reconcile must propagate on real migrate
    so the next boot/reconcile retries, and guardrail secrets remain intact across all phases."""
    from io import StringIO
    from unittest.mock import patch

    from django.apps import apps as django_apps
    from django.db import DatabaseError

    from integrations.services.credentials import CredentialManager
    from model_hub.apps import _seed_prompt_labels_after_migrate
    from model_hub.models.develop_dataset import Dataset
    from model_hub.models.prompt_base_template import PromptBaseTemplate
    from tfc.management.commands import reconcile_oss_upgrade_data as reconcile_mod

    org = Organization.objects.create(
        name=f"Guardrail Retry Org {uuid.uuid4().hex[:8]}"
    )
    blob = CredentialManager.encrypt(
        {"external_partner": {"api_key": "partner-retry-secret-xyz"}}
    )
    policy = AgentccGuardrailPolicy.objects.create(
        organization=org,
        name="__ui_guardrails__",
        checks=[
            {
                "name": "external_partner",
                "config": {"api_key": "__encrypted__"},
            }
        ],
        encrypted_check_configs=blob,
    )
    dataset = Dataset.objects.create(
        name=f"Retry Dataset {uuid.uuid4().hex[:6]}", organization=org
    )
    Dataset._base_manager.filter(pk=dataset.pk).update(dataset_config=None)

    model_hub_cfg = django_apps.get_app_config("model_hub")

    # 1. Transient DatabaseError inside reconcile_prompts must not be silently swallowed.
    with patch.object(
        PromptBaseTemplate,
        "create_default_sample_templates",
        side_effect=DatabaseError("transient connection reset"),
    ):
        with pytest.raises(DatabaseError, match="transient connection reset"):
            _seed_prompt_labels_after_migrate(sender=model_hub_cfg, using="default")

    policy.refresh_from_db()
    assert bytes(policy.encrypted_check_configs) == blob

    # 2. Retry succeeds cleanly (via both post_migrate and explicit reconcile_oss_upgrade_data
    # across expand/post-rollout/all) and repairs the previously pending dataset row.
    _seed_prompt_labels_after_migrate(sender=model_hub_cfg, using="default")
    dataset.refresh_from_db()
    assert dataset.dataset_config == {}

    for phase in ("expand", "post-rollout", "all"):
        buf = StringIO()
        call_command("reconcile_oss_upgrade_data", phase=phase, stdout=buf)
        assert "guardrails" not in json.loads(buf.getvalue())

    policy.refresh_from_db()
    assert bytes(policy.encrypted_check_configs) == blob
    assert CredentialManager.decrypt(bytes(policy.encrypted_check_configs)) == {
        "external_partner": {"api_key": "partner-retry-secret-xyz"}
    }

    # 3. Direct failure in reconcile_datasets also propagates on real migrate and retries cleanly.
    Dataset._base_manager.filter(pk=dataset.pk).update(column_config=None)
    monkeypatch.setattr(
        reconcile_mod,
        "reconcile_datasets",
        lambda **_: (_ for _ in ()).throw(RuntimeError("transient reconcile failure")),
    )
    with pytest.raises(RuntimeError, match="transient reconcile failure"):
        _seed_prompt_labels_after_migrate(sender=model_hub_cfg, using="default")

    policy.refresh_from_db()
    assert bytes(policy.encrypted_check_configs) == blob


@pytest.mark.django_db
def test_post_rollout_reconcile_invokes_seal_org_api_keys_check_and_fails_closed(
    monkeypatch,
):
    """reconcile_oss_upgrade_data --phase post-rollout runs seal_org_api_keys --status --check and fails closed."""
    from io import StringIO

    from django.core.management.base import CommandError

    from tfc.management.commands import reconcile_oss_upgrade_data as reconcile_mod

    seen_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _fake_call_command(*args, **kwargs):
        seen_calls.append((args, kwargs))
        if args and args[0] == "seal_org_api_keys":
            stdout = kwargs.get("stdout")
            if stdout is not None:
                stdout.write(
                    json.dumps({"total": 1, "sealed": 1, "legacy_plaintext": 0})
                )
            return None
        raise AssertionError(f"Unexpected call_command: {args}")

    monkeypatch.setattr(
        reconcile_mod, "_seal_command_supports_check", lambda _mod: True
    )
    monkeypatch.setattr(reconcile_mod, "call_command", _fake_call_command)

    out = StringIO()
    call_command("reconcile_oss_upgrade_data", phase="post-rollout", stdout=out)
    parsed = json.loads(out.getvalue())
    assert parsed["phase"] == "post-rollout"
    assert parsed["org_api_keys_check"]["sealed"] == 1
    assert any(
        args[:4] == ("seal_org_api_keys", "--status", "--check", "--database")
        for args, _ in seen_calls
    )

    def _failing_check(*args, **kwargs):
        raise CommandError("OrgApiKey seal/hash check failed (legacy_plaintext=1).")

    monkeypatch.setattr(reconcile_mod, "call_command", _failing_check)
    with pytest.raises(CommandError, match="OrgApiKey seal/hash check failed"):
        call_command(
            "reconcile_oss_upgrade_data", phase="post-rollout", stdout=StringIO()
        )


@pytest.mark.django_db
def test_post_rollout_reconcile_fails_closed_when_plaintext_org_api_key_remains(
    monkeypatch,
):
    """Even without an explicit mock, post-rollout fails closed if an unsealed OrgApiKey remains under active pepper."""
    from io import StringIO

    from django.core.management.base import CommandError
    from django.test import override_settings

    from accounts.management.commands import seal_org_api_keys as seal_mod
    from tfc.management.commands import reconcile_oss_upgrade_data as reconcile_mod

    monkeypatch.setattr(
        reconcile_mod,
        "reconcile_org_api_keys",
        lambda **_kw: {"status": "skipped_invalid_key"},
    )
    monkeypatch.setattr(
        seal_mod,
        "inspect_status",
        lambda **_kw: {
            "total": 2,
            "sealed": 1,
            "legacy_plaintext": 1,
            "undecryptable": 0,
            "missing_hash": 1,
            "rehash_needed": 0,
            "missing_hint": 1,
            "needs_hash_or_hint": 1,
        },
    )

    with override_settings(
        API_SECRET_PEPPER="a" * 64,
        API_SECRET_PEPPERS_RETIRED="",
    ):
        with pytest.raises(CommandError, match="legacy_plaintext=1"):
            call_command(
                "reconcile_oss_upgrade_data", phase="post-rollout", stdout=StringIO()
            )


def _guardrail_blob_total() -> int:
    return (
        AgentccGuardrailPolicy._base_manager.filter(
            encrypted_check_configs__isnull=False
        )
        .exclude(encrypted_check_configs=b"")
        .count()
    )


@pytest.mark.django_db
def test_reconcile_reports_unchanged_guardrail_blob_count_in_every_phase(
    monkeypatch,
):
    """The summary carries a before/after guardrail blob count, and no phase changes it."""
    from integrations.services.credentials import CredentialManager
    from tfc.management.commands import reconcile_oss_upgrade_data as reconcile_mod

    warnings = []
    monkeypatch.setattr(
        reconcile_mod.logger,
        "warning",
        lambda event, **kw: warnings.append(event),
    )

    org = Organization.objects.create(name=f"Blob Count Org {uuid.uuid4().hex[:8]}")
    blob = CredentialManager.encrypt({"partner": {"api_key": "count-secret"}})
    AgentccGuardrailPolicy.objects.create(
        organization=org,
        name="__ui_guardrails__",
        checks=[{"name": "partner", "config": {"api_key": "__encrypted__"}}],
        encrypted_check_configs=blob,
    )
    AgentccGuardrailPolicy.objects.create(
        organization=org, name="no-secrets", checks=[], encrypted_check_configs=None
    )
    expected = _guardrail_blob_total()
    assert expected >= 1

    for _ in range(2):
        for phase in ("expand", "post-rollout", "all"):
            summary = reconcile_mod.reconcile_all(phase=phase)
            assert summary["guardrail_secret_blobs"] == {
                "before": expected,
                "after": expected,
            }
            assert "guardrails" not in summary

    assert _guardrail_blob_total() == expected
    assert "guardrail_secret_blobs_dropped_during_reconcile" not in warnings


@pytest.mark.django_db
def test_reconcile_warns_but_does_not_raise_when_a_step_drops_guardrail_blobs(
    monkeypatch,
):
    """If a future step ever clears guardrail blobs, reconcile logs it loudly."""
    from integrations.services.credentials import CredentialManager
    from tfc.management.commands import reconcile_oss_upgrade_data as reconcile_mod

    warnings = []
    monkeypatch.setattr(
        reconcile_mod.logger,
        "warning",
        lambda event, **kw: warnings.append((event, kw)),
    )

    org = Organization.objects.create(name=f"Blob Drop Org {uuid.uuid4().hex[:8]}")
    policy = AgentccGuardrailPolicy.objects.create(
        organization=org,
        name="__ui_guardrails__",
        checks=[{"name": "partner", "config": {"api_key": "__encrypted__"}}],
        encrypted_check_configs=CredentialManager.encrypt(
            {"partner": {"api_key": "drop-secret"}}
        ),
    )
    before = _guardrail_blob_total()

    real_prompts = reconcile_mod.reconcile_prompts

    def wiping_prompts(*, using="default"):
        AgentccGuardrailPolicy._base_manager.filter(pk=policy.pk).update(
            encrypted_check_configs=None
        )
        return real_prompts(using=using)

    monkeypatch.setattr(reconcile_mod, "reconcile_prompts", wiping_prompts)

    summary = reconcile_mod.reconcile_all(phase="expand")

    assert summary["guardrail_secret_blobs"] == {
        "before": before,
        "after": before - 1,
    }
    dropped = [
        kw
        for event, kw in warnings
        if event == "guardrail_secret_blobs_dropped_during_reconcile"
    ]
    assert dropped == [{"phase": "expand", "before": before, "after": before - 1}]


GUARDRAIL_BLOB_RUNBOOK = (
    REPO_ROOT / "docs" / "ops" / "guardrail-credential-blob-check.md"
)


def _runbook_sql_blocks() -> list[str]:
    text = GUARDRAIL_BLOB_RUNBOOK.read_text()
    blocks = []
    for chunk in text.split("```sql\n")[1:]:
        blocks.append(chunk.split("\n```", 1)[0])
    return blocks


@pytest.mark.django_db
def test_guardrail_blob_runbook_queries_are_read_only_and_find_lost_credentials():
    """The operator runbook SQL flags exactly the checks whose credentials are gone."""
    import re

    from agentcc.models import AgentccOrgConfig
    from integrations.services.credentials import CredentialManager

    blocks = _runbook_sql_blocks()
    assert len(blocks) == 2
    for sql in blocks:
        assert sql.lstrip().upper().startswith("SELECT")
        assert not re.search(
            r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT)\b",
            sql,
            re.IGNORECASE,
        )
        assert "encrypted_check_configs," not in sql.split("FROM", 1)[0]

    placeholder = [{"name": "partner", "config": {"api_key": "__encrypted__"}}]
    blob = CredentialManager.encrypt({"partner": {"api_key": "runbook-secret"}})

    def make_org(label):
        return Organization.objects.create(
            name=f"Runbook {label} {uuid.uuid4().hex[:6]}"
        )

    lost_null = AgentccGuardrailPolicy.objects.create(
        organization=make_org("null"), name="__ui_guardrails__", checks=placeholder
    )
    lost_empty = AgentccGuardrailPolicy.objects.create(
        organization=make_org("empty"),
        name="__ui_guardrails__",
        checks=placeholder,
        encrypted_check_configs=b"",
    )
    kept = AgentccGuardrailPolicy.objects.create(
        organization=make_org("kept"),
        name="__ui_guardrails__",
        checks=placeholder,
        encrypted_check_configs=blob,
    )
    plain = AgentccGuardrailPolicy.objects.create(
        organization=make_org("plain"),
        name="__ui_guardrails__",
        checks=[{"name": "pii", "config": {"threshold": 0.5}}],
    )
    gone = AgentccGuardrailPolicy.objects.create(
        organization=make_org("deleted"),
        name="__ui_guardrails__",
        checks=placeholder,
        deleted=True,
    )
    # Lookalike: underscores are LIKE wildcards, so "xx" must not match.
    lookalike = AgentccGuardrailPolicy.objects.create(
        organization=make_org("lookalike"),
        name="__ui_guardrails__",
        checks=[{"name": "partner", "config": {"api_key": "xxencryptedxx"}}],
    )

    def org_config(policy, guard_value="__encrypted__"):
        return AgentccOrgConfig.objects.create(
            organization=policy.organization,
            guardrails={
                "checks": {
                    "partner": {
                        "_policy": str(policy.id),
                        "config": {"api_key": guard_value},
                    }
                }
            },
            is_active=True,
        )

    cfg_lost = org_config(lost_null)
    org_config(kept)
    org_config(plain, guard_value="plain-value")

    with connection.cursor() as cur:
        cur.execute(blocks[0])
        cols = [c.name for c in cur.description]
        rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    flagged = {str(r["policy_id"]) for r in rows}
    seeded = {str(p.id) for p in (lost_null, lost_empty, kept, plain, gone, lookalike)}
    assert flagged & seeded == {str(lost_null.id), str(lost_empty.id)}
    assert {
        r["checks_with_placeholder"] for r in rows if str(r["policy_id"]) in seeded
    } == {1}
    assert "checks" not in cols and "encrypted_check_configs" not in cols

    with connection.cursor() as cur:
        cur.execute(blocks[1])
        cols = [c.name for c in cur.description]
        rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    hits = {
        (str(r["org_config_id"]), r["policy_ref"], r["policy_missing"]) for r in rows
    }
    seeded_cfg_ids = {
        str(c.id)
        for c in AgentccOrgConfig.objects.filter(
            organization__in=[
                lost_null.organization,
                kept.organization,
                plain.organization,
            ]
        )
    }
    assert {h for h in hits if h[0] in seeded_cfg_ids} == {
        (str(cfg_lost.id), str(lost_null.id), False)
    }

    # The Django shell version in the runbook reports the same policies.
    text = GUARDRAIL_BLOB_RUNBOOK.read_text()
    shell_code = text.split("python manage.py shell -c '\n", 1)[1].split("\n'\n", 1)[0]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(shell_code, "runbook-shell", "exec"), {})
    printed = out.getvalue().splitlines()
    shell_ids = {line.split()[1] for line in printed[1:]}
    assert int(printed[0]) == len(printed) - 1
    assert shell_ids & seeded == {str(lost_null.id), str(lost_empty.id)}
    assert "runbook-secret" not in out.getvalue()
