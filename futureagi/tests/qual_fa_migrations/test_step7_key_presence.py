"""Step 7: with the encryption key unset or not a key at migrate time, the
encrypt migrations refuse before touching any row; with a different valid key
between encrypt and remove, the removal refuses (A and B) and every plaintext
or ciphertext is kept."""

import pytest

from . import harness as h

pytestmark = h.requires_qual_env

SECRET_TABLES = {
    "agentcc_webhook": ["url", "is_active", "secret", "headers"],
    "simulate_agent_definition": ["api_key"],
    "agentcc_org_config": ["cache", "a2a", "audit", "alerting", "mcp"],
}


def _digests(db):
    return {t: h.table_digest(db, t, cols) for t, cols in SECRET_TABLES.items()}


FIRST_ENCRYPT = {"prism": "prism.0047_encrypt_org_config_secrets",
                 "simulate": "simulate.0103_encrypt_agent_definition_api_key"}


@pytest.mark.parametrize("app", ["prism", "simulate"])
@pytest.mark.parametrize("key", ["empty", "not-a-key"])
def test_encrypt_migrations_refuse_before_touching_any_row(key, app):
    # Per app: a full ``migrate`` stops first at the ee migration
    # falcon_ai.0010_encrypt_connector_credentials (also a refusal), which
    # would hide the A-C guards; ``migrate <app>`` reaches them.
    name = f"step7-key-{key}-{app}"
    db = h.clone_db(h.from_seeded(), f"{h.PREFIX}_{name.replace('-', '_')}_{h.tag()}")
    h.sql(db, "DROP TABLE qual_harness_state")
    before = _digests(db)
    # (Unset is not a separate case here: with the variable absent the test
    # settings supply a stable key - see RESULT.md.)
    env = {"INTEGRATION_ENCRYPTION_KEY": "" if key == "empty" else "not-a-fernet-key"}
    migrations_before = h.sql(db, "SELECT count(*) FROM django_migrations")[0][0]
    out = h.manage(h.TO_TREE, db, "migrate", app, "-v", "2", name=name, extra_env=env)
    stopped = h.last_started(out.output)
    assert not out.ok, "migrate ran to the end without a usable encryption key"
    if key == "not-a-key":
        # Settings refuse a malformed key at start-up: no migration runs at all.
        assert stopped is None and out.says("INTEGRATION_ENCRYPTION_KEY is not a Fernet key")
        assert h.sql(db, "SELECT count(*) FROM django_migrations")[0][0] == migrations_before
        stopped = "startup (settings)"
    else:
        assert stopped == FIRST_ENCRYPT[app], f"stopped at {stopped}"
        assert out.says(h.KEY_REFUSAL if app == "prism" else h.KEY_REFUSAL_B)
    assert _digests(db) == before, "a secret table changed before the key refusal"
    for app_label, mig in (("prism", "0047_encrypt_org_config_secrets"), ("prism", "0076_encrypt_webhook_credentials"),
                           ("simulate", "0103_encrypt_agent_definition_api_key")):
        assert mig not in h.applied(db, app_label)
    h.record(name, {"exit": out.code, "refused_at": stopped, "secret_tables_unchanged": True})
    print(f"QUAL step7 key {key} migrate {app}: refused at {stopped}; secret tables unchanged")


LATER_GUARDS = [
    # (stage with the real key, then target with an empty key, what must not change)
    ("0049_merge_r7", "0050_encrypt_org_config_secret_aliases", h.KEY_REFUSAL),
    ("0050_encrypt_org_config_secret_aliases", "0051_encrypt_alert_channel_urls", h.KEY_REFUSAL),
    ("0075_webhook_credential_columns", "0076_encrypt_webhook_credentials", h.KEY_REFUSAL),
]


@pytest.mark.parametrize("stage,target,refusal", LATER_GUARDS, ids=[t for _, t, _ in LATER_GUARDS])
def test_each_later_encrypt_migration_refuses_on_its_own(stage, target, refusal):
    name = f"step7-guard-{target[:4]}"
    db = h.migrated_to("prism", stage, name)
    cols = dict(SECRET_TABLES)
    cols["agentcc_webhook"] = sorted(h.columns(db, "agentcc_webhook") & {
        "url", "is_active", "secret", "headers", "encrypted_headers", "encrypted_secret", "credential_storage_version"})
    before = {t: h.table_digest(db, t, c) for t, c in cols.items()}
    out = h.manage(h.TO_TREE, db, "migrate", "prism", target, "-v", "2", name=f"{name}-migrate",
                   extra_env={"INTEGRATION_ENCRYPTION_KEY": ""})
    assert not out.ok and h.last_started(out.output) == f"prism.{target}"
    assert out.says(refusal)
    assert {t: h.table_digest(db, t, c) for t, c in cols.items()} == before
    assert target not in h.applied(db, "prism")
    h.record(name, {"exit": out.code, "refused_at": f"prism.{target}", "secret_tables_unchanged": True})
    print(f"QUAL step7 empty key at prism.{target}: refused; secret tables unchanged")


def test_full_migrate_with_an_empty_key_stops_before_any_chain_migration():
    name = "step7-key-empty-full"
    db = h.clone_db(h.from_seeded(), f"{h.PREFIX}_{name.replace('-', '_')}_{h.tag()}")
    h.sql(db, "DROP TABLE qual_harness_state")
    before = _digests(db)
    out = h.manage(h.TO_TREE, db, "migrate", "-v", "2", name=name, extra_env={"INTEGRATION_ENCRYPTION_KEY": ""})
    assert not out.ok
    # The first key refusal of the full run is the ee migration (not read:
    # ee/ is excluded by name); no A-C migration has started by then.
    assert h.last_started(out.output) == "falcon_ai.0010_encrypt_connector_credentials"
    assert _digests(db) == before
    for app_label, mig in (("prism", "0047_encrypt_org_config_secrets"), ("prism", "0076_encrypt_webhook_credentials"),
                           ("simulate", "0103_encrypt_agent_definition_api_key")):
        assert mig not in h.applied(db, app_label)
    h.record(name, {"exit": out.code, "refused_at": h.last_started(out.output), "secret_tables_unchanged": True})
    print(f"QUAL step7 key empty full migrate: refused at {h.last_started(out.output)}; secret tables unchanged")


def test_a_different_key_at_0077_refuses_and_keeps_plaintext():
    db = h.migrated_to("prism", "0076_encrypt_webhook_credentials", "step7-wrongkey-a")
    out = h.manage(h.TO_TREE, db, "migrate", "prism", "-v", "2", name="step7-wrongkey-a-migrate",
                   extra_env={"INTEGRATION_ENCRYPTION_KEY": h.fernet_key()})
    assert not out.ok and out.says(h.REFUSAL_A)
    assert h.last_started(out.output) == "prism.0077_remove_webhook_plaintext"
    back = h.readback(db, "step7-wrongkey-a-readback", chains="A")["A"]
    assert back["plaintext_matched"] == back["seeded"] and back["decrypted_matched"] == back["seeded"]
    h.record("step7-wrongkey-a", {"exit": out.code, "refused_at": h.last_started(out.output),
                                  "plaintext_matched": back["plaintext_matched"], "seeded": back["seeded"]})
    print(f"QUAL step7 wrong key at 0077: refused; plaintext kept {back['plaintext_matched']}/{back['seeded']}")


def test_a_different_key_at_0104_refuses_and_keeps_every_ciphertext():
    db = h.migrated_to("simulate", "0103_encrypt_agent_definition_api_key", "step7-wrongkey-b")
    cols = ["id", "api_key", "encrypted_api_key"]
    digest_before = h.table_digest(db, "simulate_agent_definition", cols)
    out = h.manage(h.TO_TREE, db, "migrate", "simulate", "0104_remove_agent_definition_api_key", "-v", "2",
                   name="step7-wrongkey-b-migrate", extra_env={"INTEGRATION_ENCRYPTION_KEY": h.fernet_key()})
    back = h.readback(db, "step7-wrongkey-b-readback", chains="B")["B"]  # read with the real key
    applied = "0104_remove_agent_definition_api_key" in h.applied(db, "simulate")
    h.record("step7-wrongkey-b", {"exit": out.code, "applied_0104": applied,
                                  "matched_with_original_key": back["matched"], "seeded": back["seeded"]})
    print(f"QUAL step7 wrong key at 0104: exit={out.code} applied={applied}; "
          f"readable with the original key {back['matched']}/{back['seeded']}")
    # 0104 decrypts every row with the job's key: a different key refuses.
    assert not out.ok, "0104 dropped api_key with a key that cannot decrypt the stored values"
    assert out.says(h.REFUSAL_B_0104_UNREADABLE)
    assert not applied and "api_key" in h.columns(db, "simulate_agent_definition")
    assert back["matched"] == back["seeded"]
    assert h.table_digest(db, "simulate_agent_definition", cols) == digest_before
