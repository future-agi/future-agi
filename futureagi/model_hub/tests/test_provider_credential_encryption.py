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


def test_partial_refresh_from_db_preserves_ciphertext_oracle_guard(ctx):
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
    auth_client, ctx, monkeypatch
):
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
