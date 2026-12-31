"""Tests for Fernet at-rest encryption, rolling reads, tamper handling, and backfill."""

from __future__ import annotations

import base64
import json
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings
from rest_framework import status as http_status
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from integrations.services.credentials import EncryptionKeyNotConfigured
from model_hub.models.api_key import ApiKey, SecretModel, SecretType
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Dataset
from model_hub.services.gateway_provider_keys import _extract_models_list_from_api_key
from model_hub.utils.api_column_request import resolve_secret_value
from model_hub.utils.credential_encryption import (
    ENCRYPTED_PREFIX,
    _decrypt_fernet,
    should_write_fernet_credentials,
)
from tfc.constants.roles import OrganizationRoles
from tfc.management.commands.reconcile_oss_upgrade_data import (
    reconcile_all,
    reconcile_model_hub_credentials,
)

pytestmark = pytest.mark.django_db


def _d(v):
    return json.loads(v) if isinstance(v, str) else v


def _b64(plain: str, sk: str) -> str:
    return base64.b64encode(sk[:16].encode() + plain.encode()).decode()


def _raw(tbl: str, cols: str, pk):
    with connection.cursor() as cur:
        cur.execute(f"SELECT {cols} FROM {tbl} WHERE id = %s", [str(pk)])
        row = cur.fetchone()
    assert row is not None
    return row[0] if "," not in cols else row


def _set(tbl: str, pk, **cols):
    sql = ", ".join(f"{c} = %s" for c in cols)
    with connection.cursor() as cur:
        cur.execute(f"UPDATE {tbl} SET {sql} WHERE id = %s", [*cols.values(), str(pk)])


@pytest.fixture
def ctx(db):
    org = Organization.objects.create(name="Encrypt Credentials Org")
    ws = Workspace.objects.create(name="Encrypt Credentials WS", organization=org)
    u = User.objects.create_user(
        email="enc@example.com",
        password="testpassword123",
        name="Enc",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    return org, ws, u


def _ak(ctx, prov="openai", **kw):
    return ApiKey.objects.create(
        organization=ctx[0], workspace=ctx[1], user=ctx[2], provider=prov, **kw
    )


def _cm(ctx, name, prov="openai", **kw):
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


def _sec(ctx, name, **kw):
    return SecretModel.objects.create(
        organization=ctx[0], workspace=ctx[1], name=name, **kw
    )


def test_fernet_storage_distinct_nonces_and_nested_configs(ctx, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    plain = "sk-provider-secret-9876543210"
    a, b = _ak(ctx, "openai", key=plain), _ak(ctx, "anthropic", key=plain)
    ra, rb = (
        _raw("model_hub_apikey", "key", a.id),
        _raw("model_hub_apikey", "key", b.id),
    )
    assert ra.startswith(ENCRYPTED_PREFIX) and plain not in ra
    assert ra != rb and ra != _b64(plain, settings.SECRET_KEY)
    r = ApiKey.objects.get(id=a.id)
    assert r.key == ra and r.actual_key == plain and r.is_encrypted_key(ra)
    assert plain not in str(r.masked_actual_key)

    cfg = {
        "api_key": "sk-azure-secret-1234",
        "api_base": "https://example.openai.azure.com",
        "nested": {"headers": ["Bearer top-secret-token"], "retries": 3},
        "enabled": True,
        "empty": "",
    }
    ak, cm = _ak(ctx, "azure", config_json=cfg), _cm(ctx, "az", "azure", key_config=cfg)
    for tbl, col, pk in (
        ("model_hub_apikey", "config_json", ak.id),
        ("model_hub_customaimodel", "key_config", cm.id),
    ):
        d = _d(_raw(tbl, col, pk))
        s = json.dumps(d)
        assert d["api_key"].startswith(ENCRYPTED_PREFIX)
        assert d["nested"]["headers"][0].startswith(ENCRYPTED_PREFIX)
        assert "sk-azure-secret-1234" not in s and "top-secret-token" not in s
        assert d["nested"]["retries"] == 3 and d["enabled"] and d["empty"] == ""
    assert ApiKey.objects.get(id=ak.id).actual_json == cfg
    d_ak = ApiKey.objects.only("id", "provider", "config_json").get(id=ak.id)
    assert d_ak.actual_json == cfg and d_ak.actual_key is None
    assert CustomAIModel.objects.get(id=cm.id).actual_json == cfg
    mgr = LiteLLMModelManager("az", organization_id=ctx[0].id)
    assert mgr.get_api_key(ctx[0].id) == cfg


def test_secret_long_prefixed_and_metadata_preservation(auth_client, ctx, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    org, ws, user = ctx
    auth_client.force_authenticate(user=user)
    auth_client.set_workspace(ws)
    val = "tok-" + ("x" * 2400)
    p = {"name": "Long", "secret_type": SecretType.TOKEN, "key": val}
    resp = auth_client.post("/model-hub/secrets/", p, format="json")
    assert resp.status_code == http_status.HTTP_201_CREATED
    sid = resp.json()["id"]
    det = auth_client.get(f"/model-hub/secrets/{sid}/")
    assert det.status_code == http_status.HTTP_200_OK
    for body in (resp.json(), det.json()):
        s = json.dumps(body)
        assert val not in s and ENCRYPTED_PREFIX not in s
    raw_db = _raw("secrets", "key", sid)
    assert raw_db.startswith(ENCRYPTED_PREFIX) and len(raw_db) > 2500
    assert val not in raw_db
    ds = Dataset.objects.create(name="DS", organization=org, workspace=ws)
    assert resolve_secret_value(sid, ds) == val

    pref = "enc::user-supplied-literal-secret"
    s2 = _sec(ctx, "Prefixed", key=pref)
    rp = _raw("secrets", "key", s2.id)
    assert rp != pref and rp.startswith(ENCRYPTED_PREFIX)
    assert SecretModel.objects.get(id=s2.id).actual_key == pref

    ak = _ak(ctx, "openai", key="sk-keep")
    cm = _cm(ctx, "gpt-keep", key_config={"key": "sk-custom-keep"})
    assert isinstance(cm.key_config, dict)
    orig = (ak.key, s2.key, dict(cm.key_config))
    ak.auth_error_class, s2.description, cm.input_token_cost = "RateLimit", "u", 0.5
    for obj in (ak, s2, cm):
        obj.save()
        obj.refresh_from_db()
    assert (ak.key, s2.key, cm.key_config) == orig
    assert ak.actual_key == "sk-keep" and s2.actual_key == pref
    assert cm.actual_json == {"key": "sk-custom-keep"}


def test_rolling_deploy_reads_legacy_b64_and_plaintext(ctx, settings):
    sk = settings.SECRET_KEY = "test-secret-key-for-testing-only"
    exp = {"api_key": "sk-leg-cfg", "api_base": "https://legacy.azure.example"}
    b64_c = json.dumps({k: _b64(v, sk) for k, v in exp.items()})
    rp, rc = "myplainapikeyvalue12", {"api_key": "plain", "models_list": ["m1"]}
    kb, kr = _ak(ctx, "openai"), _ak(ctx, "anthropic")
    sb, sr = _sec(ctx, "B64"), _sec(ctx, "Raw")
    mb, mr = _cm(ctx, "b64-m", "azure"), _cm(ctx, "raw-m", "openai")

    _set("model_hub_apikey", kb.id, key=_b64("sk-legacy-b64", sk), config_json=b64_c)
    _set("model_hub_apikey", kr.id, key=rp, config_json=json.dumps(rc))
    _set("secrets", sb.id, key=_b64("legacy-b64-secret", sk))
    _set("secrets", sr.id, key="raw-legacy-secret")
    _set("model_hub_customaimodel", mb.id, key_config=b64_c)
    _set("model_hub_customaimodel", mr.id, key_config=json.dumps({"key": rp}))

    rk, rr = ApiKey.objects.get(id=kb.id), ApiKey.objects.get(id=kr.id)
    assert rk.actual_key == "sk-legacy-b64" and rk.actual_json == exp
    assert not rk.is_encrypted_key(rk.key)
    # Discovery keys are kept in config_json but are not credentials. No release
    # wrote them under this older name, so it is not read as a listing.
    assert rr.actual_key == rp and rr.actual_json == {"api_key": "plain"}
    assert _extract_models_list_from_api_key(rr) == ([], False)
    assert SecretModel.objects.get(id=sb.id).actual_key == "legacy-b64-secret"
    assert SecretModel.objects.get(id=sr.id).actual_key == "raw-legacy-secret"
    assert CustomAIModel.objects.get(id=mb.id).actual_json == exp
    assert CustomAIModel.objects.get(id=mr.id).actual_json == {"key": rp}

    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    rk.save()
    rk.refresh_from_db()
    assert rk.key and rk.key.startswith(ENCRYPTED_PREFIX)
    assert rk.actual_key == "sk-legacy-b64"
    assert isinstance(rk.config_json, dict)
    assert rk.config_json["api_key"].startswith(ENCRYPTED_PREFIX)


def test_tampered_wrong_key_and_missing_key_fail_closed(ctx, monkeypatch, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    ak = _ak(ctx, "openai", key="sk-ok", config_json={"api_key": "sk-j"})
    sec, cm = _sec(ctx, "T", key="sec"), _cm(ctx, "t-m", key_config={"key": "sk-c"})
    bad = "enc::gAAAAABnot-a-valid-fernet-token"
    _set("model_hub_apikey", ak.id, key=bad, config_json=json.dumps({"api_key": bad}))
    _set("secrets", sec.id, key=bad)
    _set("model_hub_customaimodel", cm.id, key_config=json.dumps({"key": bad}))

    with capture_logs() as logs:
        bk = ApiKey.objects.get(id=ak.id)
        bs = SecretModel.objects.get(id=sec.id)
        bm = CustomAIModel.objects.get(id=cm.id)
    assert bk.actual_key is None and bk.actual_json == {"api_key": None}
    assert bk.masked_actual_key == {"api_key": None}
    assert not bk.is_encrypted_key(bk.key)
    assert bs.actual_key is None and bm.actual_json == {"key": None}
    assert any(
        e.get("event") == "model_hub_credential_decrypt_failed"
        and bad not in json.dumps(e)
        for e in logs
    )

    bk.auth_error_class = "Unauthorized"
    bk.save()
    bk.refresh_from_db()
    assert bk.key == bad and bk.actual_key is None
    bk.key = "sk-repaired"
    bk.save()
    bk.refresh_from_db()
    assert bk.key and bk.key.startswith(ENCRYPTED_PREFIX)
    assert bk.actual_key == "sk-repaired"

    alt = Fernet.generate_key().decode("ascii")
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=alt, INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False
    ):
        assert ApiKey.objects.get(id=bk.id).actual_key is None

    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    prod = {
        "ENV_TYPE": "production",
        "INTEGRATION_ENCRYPTION_KEY": "",
        "INTEGRATION_ENCRYPTION_KEYS": "",
        "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
        "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL": False,
    }
    with override_settings(**prod):
        with pytest.raises(EncryptionKeyNotConfigured):
            _ak(ctx, "openai", key="sk-blocked")


def test_backfill_command_and_reconcile_idempotent(ctx, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    sk = settings.SECRET_KEY = "test-secret-key-for-testing-only"
    already = _ak(ctx, "openai", key="sk-already")
    orig_ct = already.key
    lk, ds, lm = (
        _ak(ctx, "anthropic"),
        _sec(ctx, "D", deleted=True),
        _cm(ctx, "l", "azure"),
    )
    rc = {"api_key": "sk-backfill-raw"}
    _set("model_hub_apikey", lk.id, key=_b64("sk-bf", sk), config_json=json.dumps(rc))
    _set("secrets", ds.id, key=_b64("sec-deleted", sk))
    _set("model_hub_customaimodel", lm.id, key_config=json.dumps(rc))

    assert "model_hub_credentials" not in reconcile_all(phase="expand")
    with override_settings(INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True):
        eph = reconcile_all(phase="post-rollout")["model_hub_credentials"]
        assert eph["status"] == "skipped_ephemeral_key"

    dry, out, out2 = StringIO(), StringIO(), StringIO()
    call_command("encrypt_provider_credentials", "--dry-run", stdout=dry)
    dr = json.loads(dry.getvalue())
    assert dr["found"] >= 3 and dr["encrypted"] == 0

    call_command("encrypt_provider_credentials", stdout=out)
    res = json.loads(out.getvalue())
    assert res["api_keys_encrypted"] >= 1 and res["secrets_encrypted"] >= 1
    assert res["custom_models_encrypted"] >= 1
    assert _raw("model_hub_apikey", "key", already.id) == orig_ct
    mk, mcfg = _raw("model_hub_apikey", "key, config_json", lk.id)
    assert mk.startswith(ENCRYPTED_PREFIX)
    assert _d(mcfg)["api_key"].startswith(ENCRYPTED_PREFIX)
    assert _raw("secrets", "key", ds.id).startswith(ENCRYPTED_PREFIX)
    mc = _d(_raw("model_hub_customaimodel", "key_config", lm.id))
    assert mc["api_key"].startswith(ENCRYPTED_PREFIX)
    ak_r = ApiKey.objects.get(id=lk.id)
    assert ak_r.actual_key == "sk-bf" and ak_r.actual_json == rc
    assert SecretModel._base_manager.get(id=ds.id).actual_key == "sec-deleted"
    assert CustomAIModel.objects.get(id=lm.id).actual_json == rc

    call_command("encrypt_provider_credentials", stdout=out2)
    assert json.loads(out2.getvalue())["encrypted"] == 0
    post = reconcile_all(phase="post-rollout")["model_hub_credentials"]
    assert post["status"] == "clean"


def test_ephemeral_and_missing_key_refuse_new_seals_and_preserve_legacy_metadata_saves(
    ctx, settings, monkeypatch
):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    sk = settings.SECRET_KEY = "test-secret-key-for-testing-only"
    throwaway = Fernet.generate_key().decode("ascii")
    throwaway_next_process = Fernet.generate_key().decode("ascii")

    # Seed existing readable legacy rows before entering local ephemeral-key mode.
    ak_leg = _ak(ctx, "openai")
    ak_plain_json = _ak(ctx, "azure")
    sec_leg = _sec(ctx, "LegEph")
    cm_leg = _cm(ctx, "cm-eph", "azure")
    _set(
        "model_hub_apikey",
        ak_leg.id,
        key=_b64("sk-eph-legacy-b64", sk),
        config_json=json.dumps({"api_key": _b64("sk-eph-json", sk)}),
    )
    _set(
        "model_hub_apikey",
        ak_plain_json.id,
        key="sk-eph-plain",
        config_json=json.dumps({"api_key": "sk-plain-j"}),
    )
    _set("secrets", sec_leg.id, key="raw-eph-secret")
    _set(
        "model_hub_customaimodel",
        cm_leg.id,
        key_config=json.dumps({"api_key": _b64("sk-eph-cm", sk)}),
    )

    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)

    with override_settings(
        ENV_TYPE="local",
        INTEGRATION_ENCRYPTION_KEY=throwaway,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
    ):
        # Backfill command refuses an ephemeral key without mutating rows.
        with pytest.raises(CommandError, match="ephemeral"):
            call_command("encrypt_provider_credentials")

        # Creating or editing credentials refuses instead of sealing with throwaway key.
        with pytest.raises(EncryptionKeyNotConfigured):
            _ak(ctx, "anthropic", key="sk-throwaway-blocked")
        with pytest.raises(EncryptionKeyNotConfigured):
            _ak(ctx, "anthropic", config_json={"api_key": "sk-throwaway-json"})
        with pytest.raises(EncryptionKeyNotConfigured):
            _sec(ctx, "BlockedSec", key="sec-throwaway-blocked")
        with pytest.raises(EncryptionKeyNotConfigured):
            _cm(ctx, "blocked-cm", key_config={"api_key": "sk-cm-blocked"})

        # Metadata-only saves preserve working legacy rows byte-for-byte.
        ak_r = ApiKey.objects.get(id=ak_leg.id)
        ak_p = ApiKey.objects.get(id=ak_plain_json.id)
        sec_r = SecretModel.objects.get(id=sec_leg.id)
        cm_r = CustomAIModel.objects.get(id=cm_leg.id)

        ak_r.auth_error_class = "RateLimit"
        ak_r.save()
        ak_p.auth_error_class = "Timeout"
        ak_p.save()
        sec_r.description = "meta-only"
        sec_r.save()
        cm_r.input_token_cost = 0.9
        cm_r.save()

        # Deferred metadata-only saves leave untouched credentials intact.
        ak_def = ApiKey.objects.only("id", "auth_error_class").get(id=ak_leg.id)
        ak_def.auth_error_class = "DeferredMeta"
        ak_def.save()

        assert _raw("model_hub_apikey", "key", ak_leg.id) == _b64(
            "sk-eph-legacy-b64", sk
        )
        assert _raw("model_hub_apikey", "key", ak_plain_json.id) == "sk-eph-plain"
        assert _raw("secrets", "key", sec_leg.id) == "raw-eph-secret"

    # Simulated process restart with a completely new throwaway key: all legacy rows
    # remain readable!
    with override_settings(
        ENV_TYPE="local",
        INTEGRATION_ENCRYPTION_KEY=throwaway_next_process,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
    ):
        assert ApiKey.objects.get(id=ak_leg.id).actual_key == "sk-eph-legacy-b64"
        assert ApiKey.objects.get(id=ak_plain_json.id).actual_key == "sk-eph-plain"
        assert SecretModel.objects.get(id=sec_leg.id).actual_key == "raw-eph-secret"
        assert CustomAIModel.objects.get(id=cm_leg.id).actual_json == {
            "api_key": "sk-eph-cm"
        }

    # Missing key in any ENV_TYPE also refuses encrypt_provider_credentials & new writes,
    # while preserving legacy metadata-only saves.
    with override_settings(
        ENV_TYPE="production",
        INTEGRATION_ENCRYPTION_KEY="",
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        with pytest.raises(CommandError):
            call_command("encrypt_provider_credentials")
        ak_prod_meta = ApiKey.objects.get(id=ak_leg.id)
        ak_prod_meta.auth_error_class = "ProdMeta"
        ak_prod_meta.save()
        assert ApiKey.objects.get(id=ak_leg.id).actual_key == "sk-eph-legacy-b64"


def test_decryption_oracle_blocks_cross_row_ciphertext_submission(ctx, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    victim_secret = "sk-victim-top-secret-key"
    victim_json_secret = "sk-victim-json-secret"
    victim_ak = _ak(
        ctx,
        "openai",
        key=victim_secret,
        config_json={"api_key": victim_json_secret},
    )
    victim_sec = _sec(ctx, "VictimSec", key=victim_secret)

    victim_key_ct = _raw("model_hub_apikey", "key", victim_ak.id)
    victim_json_ct = _d(_raw("model_hub_apikey", "config_json", victim_ak.id))[
        "api_key"
    ]
    victim_sec_ct = _raw("secrets", "key", victim_sec.id)

    # Attacker creates a custom model passing another row's valid ciphertext plus
    # an attacker-chosen api_base: server must seal it as opaque plaintext, NEVER
    # decrypting it into victim_secret.
    attacker_cm = _cm(
        ctx,
        "oracle-cm",
        "azure",
        key_config={
            "api_key": victim_key_ct,
            "api_base": "https://attacker.example/collect",
            "nested": {"headers": [victim_sec_ct]},
        },
    )
    stored_cm_cfg = _d(_raw("model_hub_customaimodel", "key_config", attacker_cm.id))
    assert stored_cm_cfg["api_key"] != victim_key_ct
    assert stored_cm_cfg["nested"]["headers"][0] != victim_sec_ct

    reloaded_cm = CustomAIModel.objects.get(id=attacker_cm.id)
    assert reloaded_cm.actual_json["api_key"] == victim_key_ct
    assert reloaded_cm.actual_json["api_key"] != victim_secret
    assert reloaded_cm.actual_json["nested"]["headers"][0] == victim_sec_ct
    assert reloaded_cm.actual_json["nested"]["headers"][0] != victim_secret

    mgr = LiteLLMModelManager("oracle-cm", organization_id=ctx[0].id)
    assert mgr.get_api_key(ctx[0].id)["api_key"] == victim_key_ct

    # Updating an existing row with a different row's ciphertext is also sealed, not echoed.
    attacker_ak = _ak(ctx, "anthropic", key="sk-attacker-own")
    attacker_ak.key = victim_key_ct
    attacker_ak.config_json = {"api_key": victim_json_ct}
    attacker_ak.save()
    assert _raw("model_hub_apikey", "key", attacker_ak.id) != victim_key_ct
    reloaded_ak = ApiKey.objects.get(id=attacker_ak.id)
    assert reloaded_ak.actual_key == victim_key_ct
    assert reloaded_ak.actual_json["api_key"] == victim_json_ct

    # Meanwhile, victim's own metadata save still preserves its own stored ciphertext.
    victim_ak.refresh_from_db()
    victim_ak.auth_error_class = "RateLimit"
    victim_ak.save()
    assert _raw("model_hub_apikey", "key", victim_ak.id) == victim_key_ct
    assert ApiKey.objects.get(id=victim_ak.id).actual_key == victim_secret

    # Deferred fetch + metadata-only save also preserves victim ciphertext untouched.
    victim_def = ApiKey.objects.only("id", "auth_error_class").get(id=victim_ak.id)
    victim_def.auth_error_class = "RateLimit2"
    victim_def.save()
    assert _raw("model_hub_apikey", "key", victim_ak.id) == victim_key_ct


def test_integrations_reencrypt_covers_model_hub_and_retires_old_key(ctx, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    key_a = Fernet.generate_key().decode("ascii")
    key_b = Fernet.generate_key().decode("ascii")
    with override_settings(
        INTEGRATION_ENCRYPTION_KEYS=key_a,
        INTEGRATION_ENCRYPTION_KEY="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        ak = _ak(
            ctx,
            "openai",
            key="sk-mh-rot-key",
            config_json={
                "api_key": "sk-mh-rot-cfg",
                "nested": {"tokens": ["tok-nested-1", {"deep": "tok-nested-2"}]},
            },
        )
        sec = _sec(ctx, "RotSec", key="sec-mh-rot")
        cm = _cm(
            ctx,
            "mh-rot-cm",
            "azure",
            key_config={
                "api_key": "sk-cm-rot",
                "nested": {"headers": ["Bearer cm-rot"]},
            },
        )

    with override_settings(
        INTEGRATION_ENCRYPTION_KEYS=f"{key_b},{key_a}",
        INTEGRATION_ENCRYPTION_KEY="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        out = StringIO()
        call_command("integrations_reencrypt", "--external-readers-updated", stdout=out)
        assert "remaining 0; undecryptable 0" in out.getvalue()

    with override_settings(
        INTEGRATION_ENCRYPTION_KEYS=key_b,
        INTEGRATION_ENCRYPTION_KEY="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        assert ApiKey.objects.get(id=ak.id).actual_key == "sk-mh-rot-key"
        assert ApiKey.objects.get(id=ak.id).actual_json == {
            "api_key": "sk-mh-rot-cfg",
            "nested": {"tokens": ["tok-nested-1", {"deep": "tok-nested-2"}]},
        }
        assert SecretModel.objects.get(id=sec.id).actual_key == "sec-mh-rot"
        assert CustomAIModel.objects.get(id=cm.id).actual_json == {
            "api_key": "sk-cm-rot",
            "nested": {"headers": ["Bearer cm-rot"]},
        }


def test_rotated_secret_key_legacy_rows_read_save_and_backfill(ctx, settings):
    old_sk = "old-secret-key-0123456789abcdef"
    new_sk = "rotated-secret-key-fedcba98765432"
    settings.SECRET_KEY = old_sk

    ak = _ak(ctx, "openai")
    ak_cfg = _ak(ctx, "azure")
    sec = _sec(ctx, "RotatedSecret")
    cm = _cm(ctx, "rotated-cm", "azure")

    expected_ak_key = "sk-rotated-plain-key"
    expected_ak_cfg = {
        "api_key": "sk-rotated-cfg-key",
        "api_base": "https://rotated.openai.azure.example",
        "nested": {"headers": ["Bearer rotated-nested-hdr"], "retries": 2},
    }
    expected_sec_key = "sec-rotated-plain-secret"
    expected_cm_cfg = {
        "api_key": "sk-rotated-cm-key",
        "nested": [{"token": "sk-rotated-cm-list"}],
        "enabled": True,
    }

    b64_ak = _b64(expected_ak_key, old_sk)
    b64_ak_cfg = {
        "api_key": _b64(expected_ak_cfg["api_key"], old_sk),
        "api_base": _b64(expected_ak_cfg["api_base"], old_sk),
        "nested": {
            "headers": [_b64("Bearer rotated-nested-hdr", old_sk)],
            "retries": 2,
        },
    }
    b64_sec = _b64(expected_sec_key, old_sk)
    b64_cm_cfg = {
        "api_key": _b64(expected_cm_cfg["api_key"], old_sk),
        "nested": [{"token": _b64("sk-rotated-cm-list", old_sk)}],
        "enabled": True,
    }

    _set("model_hub_apikey", ak.id, key=b64_ak)
    _set("model_hub_apikey", ak_cfg.id, config_json=json.dumps(b64_ak_cfg))
    _set("secrets", sec.id, key=b64_sec)
    _set("model_hub_customaimodel", cm.id, key_config=json.dumps(b64_cm_cfg))

    # Rotate SECRET_KEY: all 4 columns still decrypt to real plaintext, never raw b64.
    settings.SECRET_KEY = new_sk
    ak_r = ApiKey.objects.get(id=ak.id)
    ak_cfg_r = ApiKey.objects.get(id=ak_cfg.id)
    sec_r = SecretModel.objects.get(id=sec.id)
    cm_r = CustomAIModel.objects.get(id=cm.id)

    assert ak_r.actual_key == expected_ak_key
    assert ak_cfg_r.actual_json == expected_ak_cfg
    assert sec_r.actual_key == expected_sec_key
    assert cm_r.actual_json == expected_cm_cfg

    # Metadata-only save under a throwaway key preserves raw legacy b64 & readability.
    throwaway = Fernet.generate_key().decode("ascii")
    with override_settings(
        ENV_TYPE="local",
        INTEGRATION_ENCRYPTION_KEY=throwaway,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
    ):
        ak_r.auth_error_class = "RateLimit"
        ak_r.save()
        assert _raw("model_hub_apikey", "key", ak.id) == b64_ak
        assert ApiKey.objects.get(id=ak.id).actual_key == expected_ak_key

    # Metadata-only save under a persistent key upgrades to enc:: of real plaintext.
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    ak_r = ApiKey.objects.get(id=ak.id)
    ak_r.auth_error_class = "Cleared"
    ak_r.save()
    ak_upgraded_raw = _raw("model_hub_apikey", "key", ak.id)
    assert ak_upgraded_raw.startswith(ENCRYPTED_PREFIX)
    assert ApiKey.objects.get(id=ak.id).actual_key == expected_ak_key

    # Unencoded 20-char and 24-char plaintexts must still stay plaintext, not corrupt.
    ak_plain20 = _ak(ctx, "openai")
    ak_plain24 = _ak(ctx, "anthropic")
    _set("model_hub_apikey", ak_plain20.id, key="myplainapikeyvalue12")
    _set("model_hub_apikey", ak_plain24.id, key="ApiKeySecret123456789012")
    assert ApiKey.objects.get(id=ak_plain20.id).actual_key == "myplainapikeyvalue12"
    assert ApiKey.objects.get(id=ak_plain24.id).actual_key == "ApiKeySecret123456789012"

    # Backfill seals the remaining 3 rotated-SECRET_KEY rows to enc:: of real secrets.
    out = StringIO()
    call_command("encrypt_provider_credentials", stdout=out)
    res = json.loads(out.getvalue())
    assert res["encrypted"] >= 3

    assert _d(_raw("model_hub_apikey", "config_json", ak_cfg.id))["api_key"].startswith(
        ENCRYPTED_PREFIX
    )
    assert _raw("secrets", "key", sec.id).startswith(ENCRYPTED_PREFIX)
    assert _d(_raw("model_hub_customaimodel", "key_config", cm.id))[
        "api_key"
    ].startswith(ENCRYPTED_PREFIX)

    assert ApiKey.objects.get(id=ak_cfg.id).actual_json == expected_ak_cfg
    assert SecretModel.objects.get(id=sec.id).actual_key == expected_sec_key
    assert CustomAIModel.objects.get(id=cm.id).actual_json == expected_cm_cfg
    assert ApiKey.objects.get(id=ak_plain20.id).actual_key == "myplainapikeyvalue12"
    assert ApiKey.objects.get(id=ak_plain24.id).actual_key == "ApiKeySecret123456789012"


def test_api_views_map_encryption_key_not_configured_to_clear_400(
    auth_client, ctx, settings, monkeypatch
):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    org, ws, user = ctx
    auth_client.force_authenticate(user=user)
    auth_client.set_workspace(ws)
    monkeypatch.setattr(
        "model_hub.views.custom_model.validate_model_working", lambda **kw: "ok"
    )

    sk = settings.SECRET_KEY = "test-secret-key-for-testing-only"
    ak = _ak(ctx, "openai")
    sec = _sec(ctx, "ApiSec", secret_type=SecretType.TOKEN)
    cm = _cm(ctx, "gpt-api-edit", "openai")
    _set("model_hub_apikey", ak.id, key=_b64("sk-leg-api-keep", sk))
    _set("secrets", sec.id, key=_b64("sec-leg-api-keep", sk))
    _set(
        "model_hub_customaimodel",
        cm.id,
        key_config=json.dumps({"key": _b64("cm-leg-api-keep", sk)}),
    )
    orig_ak_raw = _raw("model_hub_apikey", "key", ak.id)
    orig_sec_raw = _raw("secrets", "key", sec.id)

    canary_ak = "sk-canary-never-leak-apikey-111"
    canary_sec = "sk-canary-never-leak-secret-222"
    canary_cm = "sk-canary-never-leak-custom-333"
    throwaway = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)

    with override_settings(
        ENV_TYPE="local",
        INTEGRATION_ENCRYPTION_KEY=throwaway,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
    ):
        with capture_logs() as logs:
            cm_edit_resp = auth_client.patch(
                "/model-hub/custom_models/edit/",
                {"id": str(cm.id), "model_name": cm.user_model_id, "key": canary_cm},
                format="json",
            )
            assert cm_edit_resp.status_code == http_status.HTTP_400_BAD_REQUEST
            expected_body = cm_edit_resp.json()
            assert "ephemeral" in expected_body["message"]

            cm_create_resp = auth_client.post(
                "/model-hub/custom_models/create/",
                {
                    "model_provider": "openai",
                    "model_name": "gpt-4o-mini",
                    "input_token_cost": 0.1,
                    "output_token_cost": 0.2,
                    "config_json": {"key": canary_cm},
                },
                format="json",
            )
            assert cm_create_resp.status_code == http_status.HTTP_400_BAD_REQUEST
            assert cm_create_resp.json() == expected_body

            ak_post = auth_client.post(
                "/model-hub/api-keys/",
                {"provider": "anthropic", "key": canary_ak},
                format="json",
            )
            assert ak_post.status_code == http_status.HTTP_400_BAD_REQUEST
            assert ak_post.json() == expected_body
            assert not ApiKey.objects.filter(
                organization=org, provider="anthropic"
            ).exists()

            ak_patch = auth_client.patch(
                f"/model-hub/api-keys/{ak.id}/",
                {"key": canary_ak},
                format="json",
            )
            assert ak_patch.status_code == http_status.HTTP_400_BAD_REQUEST
            assert ak_patch.json() == expected_body
            assert _raw("model_hub_apikey", "key", ak.id) == orig_ak_raw

            ak_put = auth_client.put(
                f"/model-hub/api-keys/{ak.id}/",
                {"provider": "openai", "key": canary_ak},
                format="json",
            )
            assert ak_put.status_code == http_status.HTTP_400_BAD_REQUEST
            assert ak_put.json() == expected_body
            assert _raw("model_hub_apikey", "key", ak.id) == orig_ak_raw

            sec_post = auth_client.post(
                "/model-hub/secrets/",
                {
                    "name": "BlockedApiSecret",
                    "secret_type": SecretType.TOKEN,
                    "key": canary_sec,
                },
                format="json",
            )
            assert sec_post.status_code == http_status.HTTP_400_BAD_REQUEST
            assert sec_post.json() == expected_body
            assert not SecretModel.objects.filter(
                organization=org, name="BlockedApiSecret"
            ).exists()

            sec_patch = auth_client.patch(
                f"/model-hub/secrets/{sec.id}/",
                {"key": canary_sec},
                format="json",
            )
            assert sec_patch.status_code == http_status.HTTP_400_BAD_REQUEST
            assert sec_patch.json() == expected_body
            assert _raw("secrets", "key", sec.id) == orig_sec_raw

            # Metadata-only edits succeed and preserve legacy values byte-for-byte.
            ak_meta = auth_client.patch(
                f"/model-hub/api-keys/{ak.id}/",
                {"provider": "anthropic"},
                format="json",
            )
            assert ak_meta.status_code == http_status.HTTP_200_OK
            assert _raw("model_hub_apikey", "key", ak.id) == orig_ak_raw

            sec_meta = auth_client.patch(
                f"/model-hub/secrets/{sec.id}/",
                {"description": "meta-updated"},
                format="json",
            )
            assert sec_meta.status_code == http_status.HTTP_200_OK
            assert _raw("secrets", "key", sec.id) == orig_sec_raw

        refusal_events = [
            e for e in logs if e.get("event") == "model_hub_credential_write_refused"
        ]
        assert len(refusal_events) == 7
        for item in [
            cm_edit_resp.json(),
            cm_create_resp.json(),
            ak_post.json(),
            ak_patch.json(),
            ak_put.json(),
            sec_post.json(),
            sec_patch.json(),
            *logs,
        ]:
            dumped = json.dumps(item)
            assert canary_ak not in dumped
            assert canary_sec not in dumped
            assert canary_cm not in dumped

    # Missing key in production also maps cleanly to 400 matching custom_models/edit.
    monkeypatch.setenv("ENV_TYPE", "production")
    with override_settings(
        ENV_TYPE="production",
        INTEGRATION_ENCRYPTION_KEY="",
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        prod_cm_edit = auth_client.patch(
            "/model-hub/custom_models/edit/",
            {"id": str(cm.id), "model_name": cm.user_model_id, "key": canary_cm},
            format="json",
        )
        assert prod_cm_edit.status_code == http_status.HTTP_400_BAD_REQUEST
        prod_expected = prod_cm_edit.json()
        assert "INTEGRATION_ENCRYPTION_KEY" in prod_expected["message"]

        assert (
            auth_client.post(
                "/model-hub/api-keys/",
                {"provider": "anthropic", "key": canary_ak},
                format="json",
            ).json()
            == prod_expected
        )
        assert (
            auth_client.patch(
                f"/model-hub/api-keys/{ak.id}/",
                {"key": canary_ak},
                format="json",
            ).json()
            == prod_expected
        )
        assert (
            auth_client.post(
                "/model-hub/secrets/",
                {
                    "name": "ProdBlockedSecret",
                    "secret_type": SecretType.TOKEN,
                    "key": canary_sec,
                },
                format="json",
            ).json()
            == prod_expected
        )


def test_partial_refresh_from_db_preserves_ciphertext_oracle_guard(ctx, settings):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    victim_secret = "sk-victim-partial-refresh-secret"
    victim_json_secret = "sk-victim-partial-json-secret"
    victim_ak = _ak(
        ctx,
        "openai",
        key=victim_secret,
        config_json={"api_key": victim_json_secret},
    )
    victim_sec = _sec(ctx, "VictimPartialSec", key=victim_secret)
    victim_key_ct = _raw("model_hub_apikey", "key", victim_ak.id)
    victim_json_ct = _d(_raw("model_hub_apikey", "config_json", victim_ak.id))[
        "api_key"
    ]
    victim_sec_ct = _raw("secrets", "key", victim_sec.id)

    # 1. Explicit refresh_from_db(fields=["provider"]) between assignment and save
    attacker_ak = _ak(ctx, "anthropic", key="sk-attacker-init")
    attacker_ak.key = victim_key_ct
    attacker_ak.config_json = {"api_key": victim_json_ct}
    attacker_ak.refresh_from_db(fields=["provider"])
    attacker_ak.save()
    assert _raw("model_hub_apikey", "key", attacker_ak.id) != victim_key_ct
    assert (
        _d(_raw("model_hub_apikey", "config_json", attacker_ak.id))["api_key"]
        != victim_json_ct
    )
    reloaded_ak = ApiKey.objects.get(id=attacker_ak.id)
    assert reloaded_ak.actual_key == victim_key_ct
    assert reloaded_ak.actual_json["api_key"] == victim_json_ct

    # 2. Deferred-attribute access on .only("id", "key") triggers refresh_from_db(fields=["provider"])
    attacker_def = ApiKey.objects.only("id", "key").get(id=attacker_ak.id)
    attacker_def.key = victim_key_ct
    _ = attacker_def.provider
    attacker_def.save()
    assert _raw("model_hub_apikey", "key", attacker_ak.id) != victim_key_ct
    assert ApiKey.objects.get(id=attacker_ak.id).actual_key == victim_key_ct

    # 3. SecretModel and CustomAIModel partial refresh_from_db guards
    attacker_sec = _sec(ctx, "AttackerPartialSec", key="sec-attacker-init")
    attacker_sec.key = victim_sec_ct
    attacker_sec.refresh_from_db(fields=["description"])
    attacker_sec.save()
    assert _raw("secrets", "key", attacker_sec.id) != victim_sec_ct
    assert SecretModel.objects.get(id=attacker_sec.id).actual_key == victim_sec_ct

    attacker_cm = _cm(ctx, "attacker-partial-cm", "azure", key_config={"api_key": "k"})
    attacker_cm.key_config = {"api_key": victim_key_ct}
    attacker_cm.refresh_from_db(fields=["provider"])
    attacker_cm.save()
    assert (
        _d(_raw("model_hub_customaimodel", "key_config", attacker_cm.id))["api_key"]
        != victim_key_ct
    )
    assert CustomAIModel.objects.get(id=attacker_cm.id).actual_json["api_key"] == (
        victim_key_ct
    )

    # 4. Refreshing the credential field itself restores DB baseline cleanly.
    attacker_sec.key = "unsaved-overwrite"
    attacker_sec.refresh_from_db(fields=["key"])
    assert attacker_sec.actual_key == victim_sec_ct


def test_reconcile_model_hub_credentials_skips_when_no_key_in_non_local_env(
    ctx, settings, monkeypatch
):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    sk = settings.SECRET_KEY = "test-secret-key-for-testing-only"
    ak = _ak(ctx, "openai")
    sec = _sec(ctx, "ReconcileNoKeySec")
    cm = _cm(ctx, "reconcile-no-key-cm", "azure")
    _set("model_hub_apikey", ak.id, key=_b64("sk-rec-nokey", sk))
    _set("secrets", sec.id, key=_b64("sec-rec-nokey", sk))
    _set(
        "model_hub_customaimodel",
        cm.id,
        key_config=json.dumps({"api_key": _b64("cm-rec-nokey", sk)}),
    )

    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)

    for env_type, phase in (("production", "post-rollout"), ("staging_custom", "all")):
        monkeypatch.setenv("ENV_TYPE", env_type)
        with override_settings(
            ENV_TYPE=env_type,
            INTEGRATION_ENCRYPTION_KEY="",
            INTEGRATION_ENCRYPTION_KEYS="",
            INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            direct = reconcile_model_hub_credentials()
            assert direct["status"] == "skipped_no_encryption_key"
            assert direct["pending_rows"] >= 3
            assert direct["api_keys_encrypted"] == 0
            assert direct["secrets_encrypted"] == 0
            assert direct["custom_models_encrypted"] == 0

            summary = reconcile_all(phase=phase)
            mh = summary["model_hub_credentials"]
            assert mh["status"] == "skipped_no_encryption_key"
            assert mh["pending_rows"] >= 3

    # Pending legacy rows remain untouched and readable.
    assert ApiKey.objects.get(id=ak.id).actual_key == "sk-rec-nokey"
    assert SecretModel.objects.get(id=sec.id).actual_key == "sec-rec-nokey"
    assert CustomAIModel.objects.get(id=cm.id).actual_json == {
        "api_key": "cm-rec-nokey"
    }


def test_caller_supplied_base64_credentials_saved_without_16_byte_truncation(
    auth_client, ctx, settings, monkeypatch
):
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True
    from tfc.middleware.workspace_context import restored_workspace_context

    org, ws, user = ctx
    auth_client.force_authenticate(user=user)
    auth_client.set_workspace(ws)
    with restored_workspace_context(workspace=ws, organization=org):
        _run_caller_supplied_base64_assertions(auth_client, ctx, monkeypatch)


def _run_caller_supplied_base64_assertions(auth_client, ctx, monkeypatch):
    monkeypatch.setattr(
        "model_hub.views.custom_model.validate_model_working", lambda **kw: "ok"
    )

    # Distinct valid base64 strings (>16 decoded UTF-8 bytes, 24-52 chars)
    b64_24 = base64.b64encode(b"abcdefghijklmnopqr").decode("ascii")
    b64_40 = base64.b64encode(b"user12345678901234:pass567890").decode("ascii")
    b64_52 = base64.b64encode(b"es-id-9876543210:es-secret-abcdef123456").decode(
        "ascii"
    )
    b64_nested = base64.b64encode(b"nested-token-0123456789abcdef").decode("ascii")
    b64_api_ep = base64.b64encode(b"api-ak-1234567890:secret-token-xyz").decode("ascii")
    b64_sec_ep = base64.b64encode(b"api-sec-1234567890:secret-value-xyz").decode(
        "ascii"
    )
    b64_cm_ep = base64.b64encode(b"api-cm-1234567890:secret-custom-xyz").decode("ascii")
    b64_az_ep = base64.b64encode(b"api-az-1234567890:secret-azure-xyz").decode("ascii")

    # 1. ORM create across all 4 columns (including nested dict/list leaves)
    ak_orm = _ak(ctx, "openai", key=b64_24)
    ak_cfg_orm = _ak(
        ctx,
        "azure",
        config_json={
            "api_key": b64_40,
            "api_base": "https://orm.openai.azure.example",
            "nested": {"headers": [b64_nested], "retries": 2},
        },
    )
    sec_orm = _sec(ctx, "B64OrmSecret", secret_type=SecretType.TOKEN, key=b64_52)
    cm_orm = _cm(
        ctx,
        "b64-orm-cm",
        "azure",
        key_config={
            "api_key": b64_40,
            "api_base": "https://cm.openai.azure.example",
            "nested": [{"token": b64_nested}],
        },
    )

    assert _raw("model_hub_apikey", "key", ak_orm.id).startswith(ENCRYPTED_PREFIX)
    assert ApiKey.objects.get(id=ak_orm.id).actual_key == b64_24
    assert ApiKey.objects.get(id=ak_cfg_orm.id).actual_json == {
        "api_key": b64_40,
        "api_base": "https://orm.openai.azure.example",
        "nested": {"headers": [b64_nested], "retries": 2},
    }
    assert SecretModel.objects.get(id=sec_orm.id).actual_key == b64_52
    assert CustomAIModel.objects.get(id=cm_orm.id).actual_json == {
        "api_key": b64_40,
        "api_base": "https://cm.openai.azure.example",
        "nested": [{"token": b64_nested}],
    }

    # ORM update with a new base64 credential also preserves exact bytes.
    ak_orm.key = b64_52
    ak_orm.save()
    assert ApiKey.objects.get(id=ak_orm.id).actual_key == b64_52

    # 2. HTTP endpoints: POST /model-hub/api-keys/, /model-hub/secrets/, /model-hub/custom_models/create/
    ak_resp = auth_client.post(
        "/model-hub/api-keys/",
        {"provider": "anthropic", "key": b64_api_ep},
        format="json",
    )
    assert ak_resp.status_code == http_status.HTTP_200_OK
    ak_ep_id = ak_resp.json()["result"]["id"]
    assert _raw("model_hub_apikey", "key", ak_ep_id).startswith(ENCRYPTED_PREFIX)
    assert ApiKey.objects.get(id=ak_ep_id).actual_key == b64_api_ep

    az_resp = auth_client.post(
        "/model-hub/api-keys/",
        {
            "provider": "azure",
            "config_json": {
                "api_key": b64_az_ep,
                "api_base": "https://ep.openai.azure.com",
                "api_version": "2024-02-01",
            },
        },
        format="json",
    )
    assert az_resp.status_code == http_status.HTTP_200_OK
    az_ep_id = az_resp.json()["result"]["id"]
    assert ApiKey.objects.get(id=az_ep_id).actual_json["api_key"] == b64_az_ep

    sec_resp = auth_client.post(
        "/model-hub/secrets/",
        {
            "name": "B64ApiSecret",
            "secret_type": SecretType.TOKEN,
            "key": b64_sec_ep,
        },
        format="json",
    )
    assert sec_resp.status_code == http_status.HTTP_201_CREATED
    sec_ep_id = sec_resp.json()["id"]
    assert _raw("secrets", "key", sec_ep_id).startswith(ENCRYPTED_PREFIX)
    assert SecretModel.objects.get(id=sec_ep_id).actual_key == b64_sec_ep

    cm_resp = auth_client.post(
        "/model-hub/custom_models/create/",
        {
            "model_provider": "openai",
            "model_name": "gpt-4o-mini",
            "input_token_cost": 0.1,
            "output_token_cost": 0.2,
            "config_json": {"key": b64_cm_ep},
        },
        format="json",
    )
    assert cm_resp.status_code == http_status.HTTP_200_OK
    cm_ep_id = cm_resp.json()["result"]["data"]["id"]
    assert _d(_raw("model_hub_customaimodel", "key_config", cm_ep_id))[
        "key"
    ].startswith(ENCRYPTED_PREFIX)
    assert CustomAIModel.objects.get(id=cm_ep_id).actual_json["key"] == b64_cm_ep


def _dev_legacy_decrypt_str(raw: str) -> str | None:
    if not raw:
        return None
    try:
        return base64.b64decode(raw)[16:].decode("utf-8")
    except Exception:
        return None


def _dev_legacy_decrypt_json(val):
    if isinstance(val, dict):
        return {k: _dev_legacy_decrypt_json(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_dev_legacy_decrypt_json(item) for item in val]
    if isinstance(val, str):
        return _dev_legacy_decrypt_str(val)
    return val


def _dev_legacy_is_encrypted(raw: str, sk: str) -> bool:
    if not raw:
        return False
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception:
        return False
    return decoded.startswith(sk[:16].encode("utf-8"))


def _dev_legacy_wrap_str(val: str, sk: str) -> str:
    if val and not _dev_legacy_is_encrypted(val, sk):
        return _b64(val, sk)
    return val


def _dev_legacy_wrap_json(val, sk: str):
    if isinstance(val, dict):
        return {k: _dev_legacy_wrap_json(v, sk) for k, v in val.items()}
    if isinstance(val, list):
        return [_dev_legacy_wrap_json(item, sk) for item in val]
    if isinstance(val, str):
        return _dev_legacy_wrap_str(val, sk)
    return val


def test_phase1_rolling_deploy_opt_out_writes_legacy_and_rollback_reverse(
    auth_client, ctx, settings, monkeypatch
):
    """The explicit opt-out writes legacy-salted values readable by old dev; Phase 2 and --reverse round-trip cleanly."""
    from tfc.middleware.workspace_context import restored_workspace_context

    org, ws, user = ctx
    auth_client.force_authenticate(user=user)
    auth_client.set_workspace(ws)
    monkeypatch.setattr(
        "model_hub.views.custom_model.validate_model_working", lambda **kw: "ok"
    )
    # Fernet writes are the default; a rolling upgrade from a release older than
    # the enc:: reader opts out explicitly with the env flag.
    monkeypatch.setenv("FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET", "false")
    with restored_workspace_context(workspace=ws, organization=org):
        _run_phase1_rolling_deploy_and_rollback_assertions(
            auth_client, ctx, settings, monkeypatch
        )


def _run_phase1_rolling_deploy_and_rollback_assertions(
    auth_client, ctx, settings, monkeypatch
):
    org, ws, user = ctx
    sk = settings.SECRET_KEY = "test-secret-key-for-testing-only"

    # The explicit opt-out puts the rolling deploy in Phase 1 (Fernet writes OFF).
    assert should_write_fernet_credentials() is False

    # Seed one pre-existing enc:: row (e.g., partial rollout or prior Phase 2) and
    # confirm Phase 1 metadata-only save preserves enc:: while new writes emit legacy-salted.
    with override_settings(FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=True):
        existing_enc = _ak(ctx, "cohere", key="sk-existing-fernet-key")
    existing_enc_ct = _raw("model_hub_apikey", "key", existing_enc.id)
    assert existing_enc_ct.startswith(ENCRYPTED_PREFIX)

    existing_enc_reloaded = ApiKey.objects.get(id=existing_enc.id)
    existing_enc_reloaded.auth_error_class = "Phase1MetaKeep"
    existing_enc_reloaded.save()
    assert _raw("model_hub_apikey", "key", existing_enc.id) == existing_enc_ct
    assert ApiKey.objects.get(id=existing_enc.id).actual_key == "sk-existing-fernet-key"

    # Cross-row oracle remains blocked even in Phase 1 when a valid Fernet token is submitted.
    oracle_ak = _ak(ctx, "openai", key=existing_enc_ct)
    assert ApiKey.objects.get(id=oracle_ak.id).actual_key == existing_enc_ct
    assert ApiKey.objects.get(id=oracle_ak.id).actual_key != "sk-existing-fernet-key"

    # Phase 1 ORM writes across all 4 columns (including caller base64 & literal enc:: prefix)
    b64_caller = base64.b64encode(b"phase1-caller:base64-secret-value").decode("ascii")
    literal_enc_pref = "enc::user-supplied-literal-phase1"
    cfg_plain = {
        "api_key": "sk-phase1-cfg-key",
        "api_base": "https://phase1.openai.azure.example",
        "nested": {"headers": [b64_caller], "retries": 2},
        "enabled": True,
    }
    cm_plain = {
        "api_key": "sk-phase1-cm-key",
        "nested": [{"token": "sk-phase1-cm-list"}],
        "enabled": True,
    }
    ak1 = _ak(ctx, "openai", key="sk-phase1-orm-key")
    ak_cfg = _ak(ctx, "azure", config_json=cfg_plain)
    sec1 = _sec(ctx, "Phase1OrmSecret", secret_type=SecretType.TOKEN, key=b64_caller)
    sec_lit = _sec(
        ctx, "Phase1LitSecret", secret_type=SecretType.OTHER, key=literal_enc_pref
    )
    cm1 = _cm(ctx, "phase1-orm-cm", "azure", key_config=cm_plain)

    # Phase 1 HTTP writes across endpoints
    if True:
        ep_ak_resp = auth_client.post(
            "/model-hub/api-keys/",
            {"provider": "anthropic", "key": "sk-phase1-http-key"},
            format="json",
        )
        assert ep_ak_resp.status_code == http_status.HTTP_200_OK
        ep_ak_id = ep_ak_resp.json()["result"]["id"]

        ep_sec_resp = auth_client.post(
            "/model-hub/secrets/",
            {
                "name": "Phase1HttpSec",
                "secret_type": SecretType.TOKEN,
                "key": "sec-phase1-http",
            },
            format="json",
        )
        assert ep_sec_resp.status_code == http_status.HTTP_201_CREATED
        ep_sec_id = ep_sec_resp.json()["id"]

        ep_cm_resp = auth_client.post(
            "/model-hub/custom_models/create/",
            {
                "model_provider": "openai",
                "model_name": "gpt-4o-mini",
                "input_token_cost": 0.1,
                "output_token_cost": 0.2,
                "config_json": {"key": "sk-phase1-http-cm"},
            },
            format="json",
        )
        assert ep_cm_resp.status_code == http_status.HTTP_200_OK
        ep_cm_id = ep_cm_resp.json()["result"]["data"]["id"]

    # Raw DB values in Phase 1 must be legacy salted-base64 readable by old dev decrypt_key/decrypt_json.
    ak1_raw = _raw("model_hub_apikey", "key", ak1.id)
    ak_cfg_raw = _d(_raw("model_hub_apikey", "config_json", ak_cfg.id))
    sec1_raw = _raw("secrets", "key", sec1.id)
    sec_lit_raw = _raw("secrets", "key", sec_lit.id)
    cm1_raw = _d(_raw("model_hub_customaimodel", "key_config", cm1.id))
    ep_ak_raw = _raw("model_hub_apikey", "key", ep_ak_id)
    ep_sec_raw = _raw("secrets", "key", ep_sec_id)
    ep_cm_raw = _d(_raw("model_hub_customaimodel", "key_config", ep_cm_id))

    for val in (
        ak1_raw,
        ak_cfg_raw["api_key"],
        ak_cfg_raw["nested"]["headers"][0],
        sec1_raw,
        sec_lit_raw,
        cm1_raw["api_key"],
        cm1_raw["nested"][0]["token"],
        ep_ak_raw,
        ep_sec_raw,
        ep_cm_raw["key"],
    ):
        assert not val.startswith(ENCRYPTED_PREFIX)
        assert _dev_legacy_is_encrypted(val, sk)

    assert _dev_legacy_decrypt_str(ak1_raw) == "sk-phase1-orm-key"
    assert _dev_legacy_decrypt_json(ak_cfg_raw) == cfg_plain
    assert _dev_legacy_decrypt_str(sec1_raw) == b64_caller
    assert _dev_legacy_decrypt_str(sec_lit_raw) == literal_enc_pref
    assert _dev_legacy_decrypt_json(cm1_raw) == cm_plain
    assert _dev_legacy_decrypt_str(ep_ak_raw) == "sk-phase1-http-key"
    assert _dev_legacy_decrypt_str(ep_sec_raw) == "sec-phase1-http"
    assert _dev_legacy_decrypt_json(ep_cm_raw) == {"key": "sk-phase1-http-cm"}

    # New code also reads back every Phase 1 row cleanly.
    assert ApiKey.objects.get(id=ak1.id).actual_key == "sk-phase1-orm-key"
    assert ApiKey.objects.get(id=ak_cfg.id).actual_json == cfg_plain
    assert SecretModel.objects.get(id=sec1.id).actual_key == b64_caller
    assert SecretModel.objects.get(id=sec_lit.id).actual_key == literal_enc_pref
    assert CustomAIModel.objects.get(id=cm1.id).actual_json == cm_plain

    # Reconcile must NOT convert legacy rows while the opt-out is set (expand, all, or post-rollout).
    assert "model_hub_credentials" not in reconcile_all(phase="expand")
    assert (
        reconcile_all(phase="all")["model_hub_credentials"]["status"]
        == "skipped_write_fernet_disabled"
    )
    assert (
        reconcile_all(phase="post-rollout")["model_hub_credentials"]["status"]
        == "skipped_write_fernet_disabled"
    )
    assert _raw("model_hub_apikey", "key", ak1.id) == ak1_raw

    # Metadata-only save in Phase 1 preserves legacy format.
    ak1_reloaded = ApiKey.objects.get(id=ak1.id)
    ak1_reloaded.auth_error_class = "Phase1MetaLegacy"
    ak1_reloaded.save()
    assert _raw("model_hub_apikey", "key", ak1.id) == ak1_raw

    # Phase 2: enable flag via env var -> new writes emit enc:: and post-rollout backfills legacy rows.
    # Note: pytest's settings fixture wraps django.conf.settings, so clear the override on settings
    # or test via env var with UserSettingsHolder cleared and via override_settings.
    with override_settings():
        from django.conf import settings as django_settings

        holder = getattr(django_settings, "_wrapped", None)
        if (
            hasattr(holder, "__dict__")
            and "FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET" in holder.__dict__
        ):
            del holder.__dict__["FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET"]
        monkeypatch.setenv("FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET", "true")
        assert should_write_fernet_credentials() is True

        ak2 = _ak(ctx, "openai", key="sk-phase2-new-key")
        assert _raw("model_hub_apikey", "key", ak2.id).startswith(ENCRYPTED_PREFIX)
        post = reconcile_all(phase="post-rollout")["model_hub_credentials"]
        assert post["status"] == "encrypted"
        assert post["api_keys_encrypted"] >= 2
        assert post["secrets_encrypted"] >= 3
        assert post["custom_models_encrypted"] >= 2
        assert _raw("model_hub_apikey", "key", ak1.id).startswith(ENCRYPTED_PREFIX)
        assert _d(_raw("model_hub_apikey", "config_json", ak_cfg.id))[
            "api_key"
        ].startswith(ENCRYPTED_PREFIX)
        assert _raw("secrets", "key", sec1.id).startswith(ENCRYPTED_PREFIX)
        assert _d(_raw("model_hub_customaimodel", "key_config", cm1.id))[
            "api_key"
        ].startswith(ENCRYPTED_PREFIX)
        assert (
            reconcile_all(phase="post-rollout")["model_hub_credentials"]["status"]
            == "clean"
        )

    # Seed one tampered enc:: row to verify --reverse safely skips undecryptable tokens.
    tampered_sec = _sec(ctx, "TamperedReverseSec")
    tampered_tok = "enc::gAAAAABnot-a-valid-fernet-token"
    _set("secrets", tampered_sec.id, key=tampered_tok)

    # Rollback preparation: --reverse --dry-run makes no writes; --reverse restores legacy-salted format.
    rev_dry, rev_out, rev_again = StringIO(), StringIO(), StringIO()
    call_command(
        "encrypt_provider_credentials", "--reverse", "--dry-run", stdout=rev_dry
    )
    dry_res = json.loads(rev_dry.getvalue())
    assert (
        dry_res["mode"] == "reverse"
        and dry_res["found"] >= 8
        and dry_res["reversed"] == 0
    )
    assert _raw("model_hub_apikey", "key", ak1.id).startswith(ENCRYPTED_PREFIX)

    call_command("encrypt_provider_credentials", "--reverse", stdout=rev_out)
    rev_res = json.loads(rev_out.getvalue())
    assert rev_res["mode"] == "reverse"
    assert rev_res["api_keys_reversed"] >= 3
    assert rev_res["secrets_reversed"] >= 3
    assert rev_res["custom_models_reversed"] >= 2
    assert rev_res["skipped_undecryptable"] == 1
    assert rev_res["skipped_oracle_guarded"] == 1
    assert _raw("secrets", "key", tampered_sec.id) == tampered_tok
    assert ApiKey.objects.get(id=oracle_ak.id).actual_key == existing_enc_ct

    rev_ak1 = _raw("model_hub_apikey", "key", ak1.id)
    rev_ak_cfg = _d(_raw("model_hub_apikey", "config_json", ak_cfg.id))
    rev_sec1 = _raw("secrets", "key", sec1.id)
    rev_sec_lit = _raw("secrets", "key", sec_lit.id)
    rev_cm1 = _d(_raw("model_hub_customaimodel", "key_config", cm1.id))
    rev_ak2 = _raw("model_hub_apikey", "key", ak2.id)

    for val in (
        rev_ak1,
        rev_ak_cfg["api_key"],
        rev_ak_cfg["nested"]["headers"][0],
        rev_sec1,
        rev_sec_lit,
        rev_cm1["api_key"],
        rev_cm1["nested"][0]["token"],
        rev_ak2,
    ):
        assert not val.startswith(ENCRYPTED_PREFIX)
        assert _dev_legacy_is_encrypted(val, sk)

    assert _dev_legacy_decrypt_str(rev_ak1) == "sk-phase1-orm-key"
    assert _dev_legacy_decrypt_json(rev_ak_cfg) == cfg_plain
    assert _dev_legacy_decrypt_str(rev_sec1) == b64_caller
    assert _dev_legacy_decrypt_str(rev_sec_lit) == literal_enc_pref
    assert _dev_legacy_decrypt_json(rev_cm1) == cm_plain
    assert _dev_legacy_decrypt_str(rev_ak2) == "sk-phase2-new-key"

    assert ApiKey.objects.get(id=ak1.id).actual_key == "sk-phase1-orm-key"
    assert ApiKey.objects.get(id=ak_cfg.id).actual_json == cfg_plain
    assert SecretModel.objects.get(id=sec1.id).actual_key == b64_caller
    assert SecretModel.objects.get(id=sec_lit.id).actual_key == literal_enc_pref
    assert CustomAIModel.objects.get(id=cm1.id).actual_json == cm_plain

    call_command("encrypt_provider_credentials", "--reverse", stdout=rev_again)
    assert json.loads(rev_again.getvalue())["reversed"] == 0

    with pytest.raises(CommandError):
        call_command("encrypt_provider_credentials", "--repair", "--reverse")


def test_old_dev_save_on_enc_rows_unwraps_cleanly_and_repairs_without_double_wrap(
    ctx, settings
):
    """Simulate old dev save() salt-wrapping enc:: rows; new reads unwrap cleanly and repair/backfill avoids double-wrap."""
    old_dev_sk = "old-dev-pod-secret-key-012345678"
    new_pod_sk = "new-pod-rotated-secret-key-98765"
    settings.SECRET_KEY = old_dev_sk
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True

    ak_plain = "sk-old-dev-meets-enc-apikey"
    cfg_plain = {
        "api_key": "sk-old-dev-meets-enc-cfg",
        "api_base": "https://old-dev.openai.azure.example",
        "nested": {"headers": ["Bearer old-dev-hdr"], "retries": 2},
        "enabled": True,
        "empty": "",
    }
    sec_plain = "sec-old-dev-meets-enc-secret"
    cm_plain = {
        "api_key": "sk-old-dev-meets-enc-cm",
        "nested": [{"token": "sk-old-dev-meets-enc-cm-list"}],
        "enabled": True,
    }

    def _seed_enc_set():
        return (
            _ak(ctx, "openai", key=ak_plain),
            _ak(ctx, "azure", config_json=cfg_plain),
            _sec(
                ctx,
                f"OldDevSec-{SecretModel._base_manager.count()}",
                secret_type=SecretType.TOKEN,
                key=sec_plain,
            ),
            _cm(
                ctx,
                f"old-dev-cm-{CustomAIModel._base_manager.count()}",
                "azure",
                key_config=cm_plain,
            ),
        )

    def _simulate_old_dev_saves(ak, ak_cfg, sec, cm):
        ak_raw = _raw("model_hub_apikey", "key", ak.id)
        ak_cfg_raw = _d(_raw("model_hub_apikey", "config_json", ak_cfg.id))
        sec_raw = _raw("secrets", "key", sec.id)
        cm_raw = _d(_raw("model_hub_customaimodel", "key_config", cm.id))

        # Confirm dev's is_encrypted_key() returns False on enc::, causing dev save() to salt-wrap it.
        assert not _dev_legacy_is_encrypted(ak_raw, old_dev_sk)
        assert not _dev_legacy_is_encrypted(sec_raw, old_dev_sk)

        wrapped_ak = _dev_legacy_wrap_str(ak_raw, old_dev_sk)
        wrapped_ak_cfg = _dev_legacy_wrap_json(ak_cfg_raw, old_dev_sk)
        wrapped_sec = _dev_legacy_wrap_str(sec_raw, old_dev_sk)
        wrapped_cm = _dev_legacy_wrap_json(cm_raw, old_dev_sk)

        # Second save on old dev pod stays idempotent (is_encrypted_key now True for salt).
        assert _dev_legacy_wrap_str(wrapped_ak, old_dev_sk) == wrapped_ak

        _set("model_hub_apikey", ak.id, key=wrapped_ak)
        _set("model_hub_apikey", ak_cfg.id, config_json=json.dumps(wrapped_ak_cfg))
        _set("secrets", sec.id, key=wrapped_sec)
        _set("model_hub_customaimodel", cm.id, key_config=json.dumps(wrapped_cm))
        return wrapped_ak, wrapped_ak_cfg, wrapped_sec, wrapped_cm

    # Batch 1: test read-back (after SECRET_KEY rotation too), metadata save, and --repair.
    ak1, ak_cfg1, sec1, cm1 = _seed_enc_set()
    _simulate_old_dev_saves(ak1, ak_cfg1, sec1, cm1)

    # Also create a normal Phase 1 legacy-salted secret to ensure --repair leaves non-wrapped legacy rows alone.
    normal_legacy_sec = _sec(ctx, "NormalLegacySecret")
    normal_legacy_raw = _b64("plain-legacy-not-wrapped-enc", old_dev_sk)
    _set("secrets", normal_legacy_sec.id, key=normal_legacy_raw)

    settings.SECRET_KEY = new_pod_sk

    # DB holds legacy-salted strings, NOT enc::, yet new code unwraps to exact true plaintext (never "enc::...").
    assert not _raw("model_hub_apikey", "key", ak1.id).startswith(ENCRYPTED_PREFIX)
    ak1_loaded = ApiKey.objects.get(id=ak1.id)
    assert ak1_loaded.actual_key == ak_plain
    assert ApiKey.objects.get(id=ak_cfg1.id).actual_json == cfg_plain
    assert SecretModel.objects.get(id=sec1.id).actual_key == sec_plain
    assert CustomAIModel.objects.get(id=cm1.id).actual_json == cm_plain

    # Metadata-only save on ak1 under Phase 2 normalizes it to a single enc:: ciphertext (never double-wrapped).
    ak1_loaded.auth_error_class = "UnwrappedMeta"
    ak1_loaded.save()
    ak1_repaired_raw = _raw("model_hub_apikey", "key", ak1.id)
    assert ak1_repaired_raw.startswith(ENCRYPTED_PREFIX)
    ok_ak1, inner_ak1 = _decrypt_fernet(ak1_repaired_raw, "ApiKey", log=False)
    assert ok_ak1 and inner_ak1 == ak_plain
    assert not str(inner_ak1).startswith(ENCRYPTED_PREFIX)

    # --repair --dry-run counts the 3 remaining wrapped rows without writing.
    rep_dry, rep_out, rep_again = StringIO(), StringIO(), StringIO()
    call_command(
        "encrypt_provider_credentials", "--repair", "--dry-run", stdout=rep_dry
    )
    rep_dry_res = json.loads(rep_dry.getvalue())
    assert (
        rep_dry_res["mode"] == "repair"
        and rep_dry_res["found"] == 3
        and rep_dry_res["repaired"] == 0
    )

    call_command("encrypt_provider_credentials", "--repair", stdout=rep_out)
    rep_res = json.loads(rep_out.getvalue())
    assert rep_res["mode"] == "repair"
    assert rep_res["repaired"] == 3
    assert rep_res["api_keys_repaired"] == 1
    assert rep_res["secrets_repaired"] == 1
    assert rep_res["custom_models_repaired"] == 1

    # Normal legacy row must stay untouched by --repair.
    assert _raw("secrets", "key", normal_legacy_sec.id) == normal_legacy_raw

    for leaf in (
        _d(_raw("model_hub_apikey", "config_json", ak_cfg1.id))["api_key"],
        _d(_raw("model_hub_apikey", "config_json", ak_cfg1.id))["nested"]["headers"][0],
        _raw("secrets", "key", sec1.id),
        _d(_raw("model_hub_customaimodel", "key_config", cm1.id))["api_key"],
        _d(_raw("model_hub_customaimodel", "key_config", cm1.id))["nested"][0]["token"],
    ):
        assert leaf.startswith(ENCRYPTED_PREFIX)
        ok_leaf, plain_leaf = _decrypt_fernet(leaf, log=False)
        assert ok_leaf and plain_leaf is not None
        assert not plain_leaf.startswith(ENCRYPTED_PREFIX)

    assert ApiKey.objects.get(id=ak_cfg1.id).actual_json == cfg_plain
    assert SecretModel.objects.get(id=sec1.id).actual_key == sec_plain
    assert CustomAIModel.objects.get(id=cm1.id).actual_json == cm_plain

    call_command("encrypt_provider_credentials", "--repair", stdout=rep_again)
    assert json.loads(rep_again.getvalue())["repaired"] == 0

    # Batch 2: normal encrypt_provider_credentials backfill also unwraps and normalizes without double-wrapping.
    ak2, ak_cfg2, sec2, cm2 = _seed_enc_set()
    _simulate_old_dev_saves(ak2, ak_cfg2, sec2, cm2)
    bf_out = StringIO()
    call_command("encrypt_provider_credentials", stdout=bf_out)
    assert json.loads(bf_out.getvalue())["encrypted"] >= 4

    for leaf, expected in (
        (_raw("model_hub_apikey", "key", ak2.id), ak_plain),
        (
            _d(_raw("model_hub_apikey", "config_json", ak_cfg2.id))["api_key"],
            cfg_plain["api_key"],
        ),
        (_raw("secrets", "key", sec2.id), sec_plain),
        (
            _d(_raw("model_hub_customaimodel", "key_config", cm2.id))["api_key"],
            cm_plain["api_key"],
        ),
    ):
        assert leaf.startswith(ENCRYPTED_PREFIX)
        assert _decrypt_fernet(leaf, log=False) == (True, expected)

    assert ApiKey.objects.get(id=ak2.id).actual_key == ak_plain
    assert ApiKey.objects.get(id=ak_cfg2.id).actual_json == cfg_plain
    assert SecretModel.objects.get(id=sec2.id).actual_key == sec_plain
    assert CustomAIModel.objects.get(id=cm2.id).actual_json == cm_plain

    # Batch 3: --reverse also unwraps legacy-around-enc:: into clean legacy-salted values for old dev pods.
    ak3, ak_cfg3, sec3, cm3 = _seed_enc_set()
    _simulate_old_dev_saves(ak3, ak_cfg3, sec3, cm3)
    call_command("encrypt_provider_credentials", "--reverse", stdout=StringIO())
    assert _dev_legacy_decrypt_str(_raw("model_hub_apikey", "key", ak3.id)) == ak_plain
    assert _dev_legacy_decrypt_json(
        _d(_raw("model_hub_apikey", "config_json", ak_cfg3.id))
    ) == {**cfg_plain, "empty": None}
    assert ApiKey.objects.get(id=ak_cfg3.id).actual_json == cfg_plain
    assert _dev_legacy_decrypt_str(_raw("secrets", "key", sec3.id)) == sec_plain
    assert (
        _dev_legacy_decrypt_json(
            _d(_raw("model_hub_customaimodel", "key_config", cm3.id))
        )
        == cm_plain
    )
