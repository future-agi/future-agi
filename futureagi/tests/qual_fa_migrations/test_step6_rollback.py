"""Step 6: what ``migrate <app> <prev>`` does for each chain, run for real on
copies of the upgraded database (and, for C, of a database stopped after
0051). Nothing is claimed that was not run; each outcome is recorded."""

import pytest

from . import harness as h
from . import synthetic

pytestmark = h.requires_qual_env

ROLLBACK_A = "Cannot reverse webhook credential migration; use reviewed pre-upgrade backup recovery"
ROLLBACK_B = "Cannot remove encrypted agent credentials; use reviewed backup recovery"


def _reverse(source, app, target, name):
    db = h.clone_db(source, f"{h.PREFIX}_{name}_{h.tag()}")
    if h.sql(db, "SELECT to_regclass('qual_harness_state') IS NOT NULL")[0][0]:
        h.sql(db, "DROP TABLE qual_harness_state")
    before = h.applied(db, app)
    out = h.manage(h.TO_TREE, db, "migrate", app, target, "-v", "2", name=name)
    after = h.applied(db, app)
    unapplied = h.unapplied_in_reverse_order(before, after, out.output, app)
    assert set(unapplied) == set(before) - set(after)  # every committed reversal, in reverse order
    started = h.unapplying(out.output)
    h.record(name, {"command": f"migrate {app} {target}", "exit": out.code, "unapplied_in_order": unapplied,
                    "unapplied_count": len(unapplied), "stopped_at": started[-1] if started else None,
                    "refusal": next((m for m in (ROLLBACK_A, ROLLBACK_B) if m in out.output), None)})
    return db, out, unapplied


@pytest.mark.parametrize("target", ["0076_encrypt_webhook_credentials", "0074_api_key_provisioning_state"])
def test_chain_a_reverse_refuses_with_the_backup_message(target):
    db, out, unapplied = _reverse(h.to_upgraded(), "prism", target, f"step6-a-{target[:4]}")
    assert not out.ok
    assert out.says(ROLLBACK_A)
    # Every later prism migration is reversed (and committed) first; the
    # refusal comes when the reverse reaches 0077.
    assert h.unapplying(out.output)[-1] == "prism.0077_remove_webhook_plaintext"
    assert "0077_remove_webhook_plaintext" in h.applied(db, "prism")
    assert "0077_remove_webhook_plaintext" not in unapplied
    # every secret still decrypts after the refused reverse
    back = h.readback(db, f"step6-a-{target[:4]}-readback", chains="A")["A"]
    assert back["decrypted_matched"] == back["seeded"] and back["mismatched_ids"] == [] and back["missing_ids"] == []
    print(f"QUAL step6 A migrate prism {target}: exit={out.code}; reversed first: {len(unapplied)} migrations {unapplied}")


@pytest.mark.parametrize("target", ["0103_encrypt_agent_definition_api_key", "0102_agent_definition_encrypted_api_key"])
def test_chain_b_reverse(target):
    db, out, unapplied = _reverse(h.to_upgraded(), "simulate", target, f"step6-b-{target[:4]}")
    back = h.readback(db, f"step6-b-{target[:4]}-readback", chains="B")["B"]
    if target.startswith("0103"):
        # 0104's reverse re-creates api_key empty; nothing is decrypted back.
        assert out.ok, out.tail()
        assert "0104_remove_agent_definition_api_key" in unapplied
        assert "api_key" in h.columns(db, "simulate_agent_definition")
        assert h.sql(db, "SELECT count(*) FROM simulate_agent_definition WHERE api_key IS NOT NULL")[0][0] == 0
        assert back["matched"] == back["seeded"] and back["missing_ids"] == []  # still readable from ciphertext
    else:
        assert not out.ok and out.says(ROLLBACK_B)
        assert h.unapplying(out.output)[-1] == "simulate.0103_encrypt_agent_definition_api_key"
        assert "0103_encrypt_agent_definition_api_key" in h.applied(db, "simulate")
        assert back["matched"] == back["seeded"] and back["missing_ids"] == [] and back["mismatched_ids"] == []
    print(f"QUAL step6 B migrate simulate {target}: exit={out.code}; unapplied={unapplied}")


def test_chain_c_reverse_from_full_to_stops_at_chain_a():
    db, out, unapplied = _reverse(h.to_upgraded(), "prism", "0046_org_config_db_defaults", "step6-c-full")
    assert not out.ok and out.says(ROLLBACK_A)
    assert h.unapplying(out.output)[-1] == "prism.0077_remove_webhook_plaintext"
    assert "0047_encrypt_org_config_secrets" in h.applied(db, "prism")
    back = h.readback(db, "step6-c-full-readback", chains="C")["C"]
    vault = sum(1 for r in synthetic.org_configs() for leaf in r["leaves"] if leaf[3] == "vault")
    assert back["missing_ids"] == [] and back["mismatched"] == []
    assert back["leaves"] == sum(len(r["leaves"]) for r in synthetic.org_configs())
    assert back["matched"] == back["leaves"] - vault  # still encrypted and readable
    print(f"QUAL step6 C from full TO: exit={out.code}; reversed first {len(unapplied)}: {unapplied}")


def test_chain_c_reverse_after_0051_restores_the_clear_values():
    db = h.migrated_to("prism", "0051_encrypt_alert_channel_urls", "step6-c-at0051")
    total = sum(len(r["leaves"]) for r in synthetic.org_configs())
    enc = h.readback(db, "step6-c-at0051-readback", chains="C")["C"]
    assert enc["missing_ids"] == [] and enc["mismatched"] == [] and enc["matched"] == enc["leaves"] == total
    db2, out, unapplied = _reverse(db, "prism", "0046_org_config_db_defaults", "step6-c-0046")
    assert out.ok, out.tail()
    assert {"0047_encrypt_org_config_secrets", "0050_encrypt_org_config_secret_aliases",
            "0051_encrypt_alert_channel_urls"} <= set(unapplied)
    back = h.readback(db2, "step6-c-0046-readback", chains="C", expect_clear=True)["C"]
    assert back["missing_ids"] == [] and back["mismatched"] == [] and back["matched"] == back["leaves"] == total
    print(f"QUAL step6 C at 0051 -> 0046: exit={out.code}; unapplied={unapplied}; clear restored {back['matched']}/{back['leaves']}")
