"""Fernet is the default at-rest format for Model Hub provider and BYOK keys.

Covers: a new write with no flag set is ``enc::``; legacy salted-base64 rows
still read; the post-rollout reconcile converts legacy rows and is idempotent;
a missing or invalid key and an unconvertible row leave rows readable and are
reported; no key value reaches logs or API responses.
"""

from __future__ import annotations

import base64
import json
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.conf import settings as django_settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings
from rest_framework import status as http_status
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.api_key import ApiKey, SecretModel, SecretType
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils import credential_encryption
from model_hub.utils.credential_encryption import (
    ENCRYPTED_PREFIX,
    WRITE_FERNET_SETTING,
    backfill_provider_credentials,
    explicit_write_fernet_choice,
    fernet_writes_opted_out,
    should_write_fernet_credentials,
)
from tfc.constants.roles import OrganizationRoles
from tfc.management.commands.reconcile_oss_upgrade_data import (
    reconcile_all,
    reconcile_model_hub_credentials,
)

pytestmark = pytest.mark.django_db


def _legacy(plain: str) -> str:
    salt = str(django_settings.SECRET_KEY)[:16].encode("utf-8")
    return base64.b64encode(salt + plain.encode("utf-8")).decode("ascii")


def _legacy_bytes(raw: bytes) -> str:
    salt = str(django_settings.SECRET_KEY)[:16].encode("utf-8")
    return base64.b64encode(salt + raw).decode("ascii")


def _raw(tbl: str, col: str, pk):
    with connection.cursor() as cur:
        cur.execute(f"SELECT {col} FROM {tbl} WHERE id = %s", [str(pk)])
        row = cur.fetchone()
    assert row is not None
    val = row[0]
    if col in ("config_json", "key_config") and isinstance(val, str):
        return json.loads(val)
    return val


def _set(tbl: str, pk, **cols):
    sql = ", ".join(f"{c} = %s" for c in cols)
    with connection.cursor() as cur:
        cur.execute(f"UPDATE {tbl} SET {sql} WHERE id = %s", [*cols.values(), str(pk)])


def _no_key_overrides(env_type: str, key: str):
    return override_settings(
        ENV_TYPE=env_type,
        INTEGRATION_ENCRYPTION_KEY=key,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    )


@pytest.fixture(autouse=True)
def _flag_unset(monkeypatch):
    """Run every test with the operator flag unset (the default install)."""
    monkeypatch.delenv(WRITE_FERNET_SETTING, raising=False)
    credential_encryption._warn_default_write_unavailable.cache_clear()
    yield
    credential_encryption._warn_default_write_unavailable.cache_clear()


@pytest.fixture
def ctx(db):
    org = Organization.objects.create(name="Fernet Default Org")
    ws = Workspace.objects.create(name="Fernet Default WS", organization=org)
    user = User.objects.create_user(
        email="fernet-default@example.com",
        password="testpassword123",
        name="Fernet Default",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    return org, ws, user


def _ak(ctx, prov="openai", **kw):
    return ApiKey.objects.create(
        organization=ctx[0], workspace=ctx[1], user=ctx[2], provider=prov, **kw
    )


def _sec(ctx, name, **kw):
    return SecretModel.objects.create(
        organization=ctx[0], workspace=ctx[1], name=name, **kw
    )


def _cm(ctx, name, prov="azure", **kw):
    return CustomAIModel.objects.create(
        organization=ctx[0],
        workspace=ctx[1],
        user=ctx[2],
        user_model_id=name,
        provider=prov,
        input_token_cost=0.1,
        output_token_cost=0.2,
        **kw,
    )


def _logs_text(logs) -> str:
    return json.dumps(logs, default=str)


def test_flag_unset_means_fernet_and_false_is_an_explicit_opt_out(monkeypatch):
    assert explicit_write_fernet_choice() is None
    assert should_write_fernet_credentials() is True
    assert fernet_writes_opted_out() is False

    for off in ("false", "0", "no", "off"):
        monkeypatch.setenv(WRITE_FERNET_SETTING, off)
        assert explicit_write_fernet_choice() is False
        assert should_write_fernet_credentials() is False
        assert fernet_writes_opted_out() is True

    monkeypatch.setenv(WRITE_FERNET_SETTING, "  ")
    assert explicit_write_fernet_choice() is None
    assert should_write_fernet_credentials() is True

    monkeypatch.setenv(WRITE_FERNET_SETTING, "true")
    assert should_write_fernet_credentials() is True
    assert fernet_writes_opted_out() is False


def test_new_orm_writes_are_fernet_by_default(ctx):
    plain = "sk-default-fernet-orm-0123456789"
    cfg = {"api_key": "sk-default-cfg-key", "nested": {"token": "tok-default-nested"}}
    with capture_logs() as logs:
        ak = _ak(ctx, "openai", key=plain)
        ak_cfg = _ak(ctx, "azure", config_json=cfg)
        sec = _sec(ctx, "DefaultSec", secret_type=SecretType.TOKEN, key="sec-default")
        cm = _cm(ctx, "default-cm", key_config={"api_key": "sk-default-cm"})

    raw_key = _raw("model_hub_apikey", "key", ak.id)
    assert raw_key.startswith(ENCRYPTED_PREFIX)
    assert plain not in raw_key and raw_key != _legacy(plain)
    raw_cfg = _raw("model_hub_apikey", "config_json", ak_cfg.id)
    assert raw_cfg["api_key"].startswith(ENCRYPTED_PREFIX)
    assert raw_cfg["nested"]["token"].startswith(ENCRYPTED_PREFIX)
    assert _raw("secrets", "key", sec.id).startswith(ENCRYPTED_PREFIX)
    assert _raw("model_hub_customaimodel", "key_config", cm.id)["api_key"].startswith(
        ENCRYPTED_PREFIX
    )

    assert ApiKey.objects.get(id=ak.id).actual_key == plain
    assert ApiKey.objects.get(id=ak_cfg.id).actual_json == cfg
    assert SecretModel.objects.get(id=sec.id).actual_key == "sec-default"
    assert CustomAIModel.objects.get(id=cm.id).actual_json == {
        "api_key": "sk-default-cm"
    }

    text = _logs_text(logs)
    for secret in (plain, "sk-default-cfg-key", "sec-default", "sk-default-cm"):
        assert secret not in text
    assert raw_key not in text


def test_new_and_edited_http_keys_are_fernet_and_never_returned(auth_client, ctx):
    from tfc.middleware.workspace_context import restored_workspace_context

    org, ws, user = ctx
    auth_client.force_authenticate(user=user)
    auth_client.set_workspace(ws)
    plain = "sk-http-default-fernet-9876543210"
    edited = "sk-http-edited-fernet-1234567890"
    with restored_workspace_context(workspace=ws, organization=org):
        with capture_logs() as logs:
            created = auth_client.post(
                "/model-hub/api-keys/",
                {"provider": "anthropic", "key": plain},
                format="json",
            )
            assert created.status_code == http_status.HTTP_200_OK
            ak_id = created.json()["result"]["id"]
            raw_created = _raw("model_hub_apikey", "key", ak_id)

            # Saving the same provider again edits the stored key.
            again = auth_client.post(
                "/model-hub/api-keys/",
                {"provider": "anthropic", "key": edited},
                format="json",
            )
            assert again.status_code == http_status.HTTP_200_OK
            listed = auth_client.get("/model-hub/api-keys/")

        assert raw_created.startswith(ENCRYPTED_PREFIX)
        row = ApiKey.objects.filter(
            organization=org, workspace=ws, provider="anthropic"
        ).first()
        assert row is not None
        raw_edited = _raw("model_hub_apikey", "key", row.id)
        assert raw_edited.startswith(ENCRYPTED_PREFIX)
        assert row.actual_key in (plain, edited)

    bodies = created.content.decode() + again.content.decode() + listed.content.decode()
    for value in (plain, edited, raw_created, raw_edited, _legacy(plain)):
        assert value not in bodies
    text = _logs_text(logs)
    for value in (plain, edited, raw_created, raw_edited):
        assert value not in text


def test_legacy_rows_still_decrypt_under_the_default(ctx):
    ak, sec, cm = _ak(ctx, "openai"), _sec(ctx, "LegacySec"), _cm(ctx, "legacy-cm")
    _set(
        "model_hub_apikey",
        ak.id,
        key=_legacy("sk-legacy-read"),
        config_json=json.dumps({"api_key": _legacy("sk-legacy-cfg")}),
    )
    _set("secrets", sec.id, key=_legacy("sec-legacy-read"))
    _set(
        "model_hub_customaimodel",
        cm.id,
        key_config=json.dumps({"api_key": _legacy("sk-legacy-cm")}),
    )
    r = ApiKey.objects.get(id=ak.id)
    assert r.actual_key == "sk-legacy-read"
    assert r.actual_json == {"api_key": "sk-legacy-cfg"}
    assert SecretModel.objects.get(id=sec.id).actual_key == "sec-legacy-read"
    assert CustomAIModel.objects.get(id=cm.id).actual_json == {
        "api_key": "sk-legacy-cm"
    }


def test_reconcile_converts_legacy_rows_by_default_and_is_idempotent(ctx):
    ak, sec, cm = _ak(ctx, "openai"), _sec(ctx, "RecSec"), _cm(ctx, "rec-cm")
    legacy_key = _legacy("sk-rec-default")
    _set(
        "model_hub_apikey",
        ak.id,
        key=legacy_key,
        config_json=json.dumps({"api_key": _legacy("sk-rec-cfg")}),
    )
    _set("secrets", sec.id, key="sec-rec-plaintext")
    _set(
        "model_hub_customaimodel",
        cm.id,
        key_config=json.dumps({"api_key": _legacy("sk-rec-cm")}),
    )

    assert "model_hub_credentials" not in reconcile_all(phase="expand")
    assert _raw("model_hub_apikey", "key", ak.id) == legacy_key

    with capture_logs() as logs:
        first = reconcile_all(phase="post-rollout")["model_hub_credentials"]
    assert first["status"] == "encrypted"
    assert first["failed_rows"] == 0
    assert first["api_keys_encrypted"] >= 1
    assert first["secrets_encrypted"] >= 1
    assert first["custom_models_encrypted"] >= 1

    raw_key = _raw("model_hub_apikey", "key", ak.id)
    raw_cfg = _raw("model_hub_apikey", "config_json", ak.id)
    raw_sec = _raw("secrets", "key", sec.id)
    raw_cm = _raw("model_hub_customaimodel", "key_config", cm.id)
    for val in (raw_key, raw_cfg["api_key"], raw_sec, raw_cm["api_key"]):
        assert val.startswith(ENCRYPTED_PREFIX)
    assert ApiKey.objects.get(id=ak.id).actual_key == "sk-rec-default"
    assert ApiKey.objects.get(id=ak.id).actual_json == {"api_key": "sk-rec-cfg"}
    assert SecretModel.objects.get(id=sec.id).actual_key == "sec-rec-plaintext"
    assert CustomAIModel.objects.get(id=cm.id).actual_json == {"api_key": "sk-rec-cm"}

    # Rerun: nothing pending, nothing rewritten.
    assert reconcile_all(phase="post-rollout")["model_hub_credentials"] == {
        "status": "clean",
        "api_keys_encrypted": 0,
        "secrets_encrypted": 0,
        "custom_models_encrypted": 0,
    }
    assert reconcile_all(phase="all")["model_hub_credentials"]["status"] == "clean"
    assert _raw("model_hub_apikey", "key", ak.id) == raw_key
    assert _raw("secrets", "key", sec.id) == raw_sec

    text = _logs_text(logs) + json.dumps(first)
    for secret in ("sk-rec-default", "sk-rec-cfg", "sec-rec-plaintext", "sk-rec-cm"):
        assert secret not in text
    assert legacy_key not in text and raw_key not in text


def test_reconcile_keeps_an_unconvertible_row_readable_and_reports_it(ctx):
    bad, good = _ak(ctx, "openai"), _ak(ctx, "anthropic")
    # Salted legacy value whose payload is not UTF-8: it cannot be converted.
    bad_raw = _legacy_bytes(b"\xff\xfe\xfdnot-utf8")
    _set("model_hub_apikey", bad.id, key=bad_raw)
    _set("model_hub_apikey", good.id, key=_legacy("sk-good-row"))

    with capture_logs() as logs:
        res = reconcile_model_hub_credentials()
    assert res["status"] == "partial"
    assert res["failed_rows"] == 1
    assert res["api_keys_encrypted"] == 1
    assert _raw("model_hub_apikey", "key", bad.id) == bad_raw
    assert _raw("model_hub_apikey", "key", good.id).startswith(ENCRYPTED_PREFIX)
    assert ApiKey.objects.get(id=good.id).actual_key == "sk-good-row"
    failed = [
        e for e in logs if e["event"] == "model_hub_credential_reencrypt_row_failed"
    ]
    assert len(failed) == 1 and failed[0]["pk"] == str(bad.id)
    assert bad_raw not in _logs_text(logs)

    # Rerun: the good row is not touched again; the bad row is still reported.
    again = reconcile_model_hub_credentials()
    assert again["status"] == "partial"
    assert again["failed_rows"] == 1 and again["api_keys_encrypted"] == 0
    assert _raw("model_hub_apikey", "key", bad.id) == bad_raw

    # The explicit operator command keeps failing loudly on the same row.
    with pytest.raises(ValueError):
        backfill_provider_credentials()


@pytest.mark.parametrize("bad_key", ["", "your-fernet-key"])
def test_missing_or_invalid_key_keeps_legacy_rows_and_writes_readable(
    ctx, monkeypatch, bad_key
):
    ak = _ak(ctx, "openai")
    legacy_key = _legacy("sk-nokey-legacy")
    _set("model_hub_apikey", ak.id, key=legacy_key)

    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    with _no_key_overrides("production", bad_key):
        with capture_logs() as logs:
            assert should_write_fernet_credentials() is False
            res = reconcile_model_hub_credentials()
            # The full pass reaches this step for a missing and a malformed key.
            full = reconcile_all(phase="post-rollout")
            summary = full["model_hub_credentials"]
            # A new key still saves (legacy encoding) instead of failing.
            fresh = _ak(ctx, "anthropic", key="sk-nokey-new")
        assert res["status"] == "skipped_no_encryption_key"
        assert res["pending_rows"] >= 1 and res["api_keys_encrypted"] == 0
        assert summary["status"] == "skipped_no_encryption_key"
        assert full["status"] == "partial"
        assert "model_hub_credentials" in full["skipped_steps"]
        assert _raw("model_hub_apikey", "key", ak.id) == legacy_key
        fresh_raw = _raw("model_hub_apikey", "key", fresh.id)
        assert not fresh_raw.startswith(ENCRYPTED_PREFIX)
        assert ApiKey.objects.get(id=fresh.id).actual_key == "sk-nokey-new"
        assert ApiKey.objects.get(id=ak.id).actual_key == "sk-nokey-legacy"

    warned = [
        e
        for e in logs
        if e["event"] == "model_hub_credential_fernet_default_unavailable"
    ]
    assert len(warned) == 1
    text = _logs_text(logs)
    for value in ("sk-nokey-legacy", "sk-nokey-new", legacy_key, fresh_raw):
        assert value not in text
    if bad_key:
        assert bad_key not in text


def _plaintext_monitor(ctx, url: str):
    from tracer.models.monitor import UserAlertMonitor

    monitor = UserAlertMonitor.objects.create(
        name="Reconcile Key Monitor",
        metric_type="latency",
        organization=ctx[0],
        threshold_operator="greater_than",
    )
    table = UserAlertMonitor._meta.db_table
    _set(table, monitor.pk, slack_webhook_url=url)
    assert _raw(table, "slack_webhook_url", monitor.pk) == url
    return table, monitor.pk


@pytest.mark.parametrize("phase", ["post-rollout", "all"])
def test_invalid_key_skips_monitor_step_and_later_steps_still_run(
    ctx, monkeypatch, phase
):
    """A malformed key skips the monitor step instead of aborting the pass."""
    plain_url = "https://hooks.slack.com/services/T900/B900/plain-monitor"
    table, monitor_pk = _plaintext_monitor(ctx, plain_url)
    ak = _ak(ctx, "openai")
    legacy_key = _legacy("sk-badkey-legacy")
    _set("model_hub_apikey", ak.id, key=legacy_key)

    bad_key = "your-fernet-key"
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    with _no_key_overrides("production", bad_key):
        with capture_logs() as logs:
            summary = reconcile_all(phase=phase)

    # The monitor step reports the skip and leaves the row for a later run.
    assert summary["monitors"] == {
        "monitor_rows_encrypted": 0,
        "pending_plaintext_rows": 1,
        "status": "skipped_invalid_key",
    }
    assert _raw(table, "slack_webhook_url", monitor_pk) == plain_url

    # The steps after it still ran.
    mh = summary["model_hub_credentials"]
    assert mh["status"] == "skipped_no_encryption_key"
    assert mh["pending_rows"] >= 1
    assert _raw("model_hub_apikey", "key", ak.id) == legacy_key
    assert "org_api_keys" in summary
    assert "mcp_usage" in summary
    assert "guardrail_secret_blobs" in summary

    # The pass ends with a partial status naming the skipped steps, in order.
    assert summary["status"] == "partial"
    assert summary["skipped_steps"][:2] == ["monitors", "model_hub_credentials"]

    events = [e["event"] for e in logs]
    assert "monitor_delivery_credentials_encrypt_skipped" in events
    assert "oss_upgrade_reconcile_partial" in events
    text = _logs_text(logs)
    for value in (bad_key, plain_url, "sk-badkey-legacy", legacy_key):
        assert value not in text

    # With a valid key, the same pass encrypts the monitor row.
    with _no_key_overrides("production", Fernet.generate_key().decode("ascii")):
        fixed = reconcile_all(phase=phase)
    assert fixed["monitors"] == {"monitor_rows_encrypted": 1, "status": "encrypted"}
    assert fixed["model_hub_credentials"]["status"] == "encrypted"
    assert "monitors" not in fixed["skipped_steps"]
    assert "model_hub_credentials" not in fixed["skipped_steps"]
    assert _raw(table, "slack_webhook_url", monitor_pk).startswith("enc:v1:")


INVALID_KEY_ERROR = "INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key"


def _run_reconcile_command(phase: str):
    out, err = StringIO(), StringIO()
    call_command("reconcile_oss_upgrade_data", phase=phase, stdout=out, stderr=err)
    return out, err


@pytest.mark.parametrize("phase", ["post-rollout", "all"])
@pytest.mark.parametrize("with_monitor_row", [True, False])
def test_invalid_key_fails_command_after_every_step_ran(
    ctx, monkeypatch, phase, with_monitor_row
):
    """A malformed key exits non-zero, but only after all steps ran and the
    summary was written; no key, URL or credential value is printed or logged.
    """
    plain_url = "https://hooks.slack.com/services/T901/B901/plain-exit-code"
    if with_monitor_row:
        table, monitor_pk = _plaintext_monitor(ctx, plain_url)
    ak = _ak(ctx, "openai")
    legacy_key = _legacy("sk-exitcode-legacy")
    _set("model_hub_apikey", ak.id, key=legacy_key)

    bad_key = "your-fernet-key"
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    out, err = StringIO(), StringIO()
    with _no_key_overrides("production", bad_key):
        with capture_logs() as logs:
            with pytest.raises(CommandError, match=INVALID_KEY_ERROR) as exc:
                call_command(
                    "reconcile_oss_upgrade_data",
                    phase=phase,
                    stdout=out,
                    stderr=err,
                )

    # Non-zero exit for the post-upgrade Job.
    assert exc.value.returncode == 1
    assert "monitors" in str(exc.value)

    # The summary was written before the error, and the later steps ran.
    summary = json.loads(out.getvalue())
    assert summary["status"] == "partial"
    assert summary["monitors"]["status"] == "skipped_invalid_key"
    assert summary["monitors"]["pending_plaintext_rows"] == (
        1 if with_monitor_row else 0
    )
    assert summary["model_hub_credentials"]["status"] == "skipped_no_encryption_key"
    assert summary["model_hub_credentials"]["pending_rows"] >= 1
    assert "org_api_keys" in summary
    assert "mcp_usage" in summary
    assert "org_api_keys_check" in summary
    assert summary["skipped_steps"][:2] == ["monitors", "model_hub_credentials"]
    assert _raw("model_hub_apikey", "key", ak.id) == legacy_key
    if with_monitor_row:
        assert _raw(table, "slack_webhook_url", monitor_pk) == plain_url

    # No key, URL or credential value in stdout, stderr, the error or logs.
    printed = "\n".join(
        (out.getvalue(), err.getvalue(), str(exc.value), _logs_text(logs))
    )
    for value in (bad_key, plain_url, "sk-exitcode-legacy", legacy_key):
        assert value not in printed


def test_missing_key_still_exits_zero_with_partial_summary(ctx, monkeypatch):
    """No key (a local or not-yet-configured install) is not an error."""
    plain_url = "https://hooks.slack.com/services/T902/B902/plain-no-key"
    _plaintext_monitor(ctx, plain_url)
    ak = _ak(ctx, "openai")
    _set("model_hub_apikey", ak.id, key=_legacy("sk-nokey-exit"))

    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    with _no_key_overrides("production", ""):
        out, err = _run_reconcile_command("post-rollout")

    summary = json.loads(out.getvalue())
    assert summary["status"] == "partial"
    assert summary["monitors"]["status"] == "skipped_no_key"
    assert summary["model_hub_credentials"]["status"] == "skipped_no_encryption_key"
    assert plain_url not in out.getvalue() + err.getvalue()


def test_explicit_opt_out_skips_reconcile_and_keeps_legacy_writes(ctx, monkeypatch):
    monkeypatch.setenv(WRITE_FERNET_SETTING, "false")
    ak = _ak(ctx, "openai", key="sk-opt-out")
    raw = _raw("model_hub_apikey", "key", ak.id)
    assert raw == _legacy("sk-opt-out")
    res = reconcile_model_hub_credentials()
    assert res["status"] == "skipped_write_fernet_disabled"
    assert _raw("model_hub_apikey", "key", ak.id) == raw

    monkeypatch.delenv(WRITE_FERNET_SETTING)
    assert reconcile_model_hub_credentials()["status"] == "encrypted"
    assert _raw("model_hub_apikey", "key", ak.id).startswith(ENCRYPTED_PREFIX)
    assert ApiKey.objects.get(id=ak.id).actual_key == "sk-opt-out"


def test_rollback_reverse_restores_legacy_rows_after_default_fernet(ctx, monkeypatch):
    """Default enc:: rows convert back to the legacy encoding an older release reads."""
    ak = _ak(ctx, "openai", key="sk-rollback-new")
    ak_cfg = _ak(ctx, "azure", config_json={"api_key": "sk-rollback-cfg"})
    sec = _sec(ctx, "RollbackSec", secret_type=SecretType.TOKEN, key="sec-rollback")
    cm = _cm(ctx, "rollback-cm", key_config={"api_key": "sk-rollback-cm"})
    legacy_row = _ak(ctx, "anthropic")
    _set("model_hub_apikey", legacy_row.id, key=_legacy("sk-rollback-legacy"))
    assert reconcile_model_hub_credentials()["status"] == "encrypted"
    assert _raw("model_hub_apikey", "key", legacy_row.id).startswith(ENCRYPTED_PREFIX)

    monkeypatch.setenv(WRITE_FERNET_SETTING, "false")
    out, again = StringIO(), StringIO()
    with capture_logs() as logs:
        call_command("encrypt_provider_credentials", "--reverse", stdout=out)
    res = json.loads(out.getvalue())
    assert res["mode"] == "reverse" and res["skipped_undecryptable"] == 0
    assert res["api_keys_reversed"] >= 3 and res["secrets_reversed"] >= 1
    assert res["custom_models_reversed"] >= 1

    expected = {
        _raw("model_hub_apikey", "key", ak.id): "sk-rollback-new",
        _raw("model_hub_apikey", "config_json", ak_cfg.id)["api_key"]: (
            "sk-rollback-cfg"
        ),
        _raw("secrets", "key", sec.id): "sec-rollback",
        _raw("model_hub_customaimodel", "key_config", cm.id)["api_key"]: (
            "sk-rollback-cm"
        ),
        _raw("model_hub_apikey", "key", legacy_row.id): "sk-rollback-legacy",
    }
    for raw, plain in expected.items():
        # Exactly what an older release stores and reads: base64(SECRET_KEY[:16] + key).
        assert not raw.startswith(ENCRYPTED_PREFIX)
        assert raw == _legacy(plain)
        salt = str(django_settings.SECRET_KEY)[:16].encode("utf-8")
        assert base64.b64decode(raw)[len(salt) :].decode("utf-8") == plain

    # New code still reads every reversed row.
    assert ApiKey.objects.get(id=ak.id).actual_key == "sk-rollback-new"
    assert ApiKey.objects.get(id=ak_cfg.id).actual_json == {
        "api_key": "sk-rollback-cfg"
    }
    assert SecretModel.objects.get(id=sec.id).actual_key == "sec-rollback"
    assert CustomAIModel.objects.get(id=cm.id).actual_json == {
        "api_key": "sk-rollback-cm"
    }
    assert ApiKey.objects.get(id=legacy_row.id).actual_key == "sk-rollback-legacy"

    call_command("encrypt_provider_credentials", "--reverse", stdout=again)
    assert json.loads(again.getvalue())["reversed"] == 0
    # With the opt-out still set, the post-rollout pass does not re-encrypt them.
    assert (
        reconcile_model_hub_credentials()["status"] == "skipped_write_fernet_disabled"
    )
    assert _raw("model_hub_apikey", "key", ak.id) == _legacy("sk-rollback-new")

    text = _logs_text(logs) + out.getvalue()
    for plain in expected.values():
        assert plain not in text
