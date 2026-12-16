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
from model_hub.utils.credential_encryption import ENCRYPTED_PREFIX
from tfc.constants.roles import OrganizationRoles
from tfc.management.commands.reconcile_oss_upgrade_data import reconcile_all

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


def test_secret_long_prefixed_and_metadata_preservation(auth_client, ctx):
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
    assert rr.actual_key == rp and rr.actual_json == rc
    assert _extract_models_list_from_api_key(rr) == (["m1"], False)
    assert SecretModel.objects.get(id=sb.id).actual_key == "legacy-b64-secret"
    assert SecretModel.objects.get(id=sr.id).actual_key == "raw-legacy-secret"
    assert CustomAIModel.objects.get(id=mb.id).actual_json == exp
    assert CustomAIModel.objects.get(id=mr.id).actual_json == {"key": rp}

    rk.save()
    rk.refresh_from_db()
    assert rk.key and rk.key.startswith(ENCRYPTED_PREFIX)
    assert rk.actual_key == "sk-legacy-b64"
    assert isinstance(rk.config_json, dict)
    assert rk.config_json["api_key"].startswith(ENCRYPTED_PREFIX)


def test_tampered_wrong_key_and_missing_key_fail_closed(ctx, monkeypatch):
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


def test_decryption_oracle_blocks_cross_row_ciphertext_submission(ctx):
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
        call_command("integrations_reencrypt", stdout=out)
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
