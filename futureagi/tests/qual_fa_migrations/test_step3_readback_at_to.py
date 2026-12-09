"""Step 3: at TO every seeded secret decrypts, through TO's real codecs, to
EXACTLY its seeded value (compared per row id inside the readback); the
plaintext columns are gone only with 100% matched."""

from . import harness as h
from . import synthetic

pytestmark = h.requires_qual_env


def test_every_seeded_secret_decrypts_to_its_seeded_value_at_to():
    db = h.to_upgraded()
    back = h.readback(db, "step3-readback")
    a, b, c = back["A"], back["B"], back["C"]
    # A: agentcc_webhook (0075 -> 0076 -> 0077)
    assert a["missing_ids"] == [] and a["mismatched_ids"] == []
    assert a["decrypted_matched"] == a["rows"] == a["seeded"] == len(synthetic.webhooks())
    assert a["plaintext_columns"] == [] and a["encrypted_columns_present"] is True  # neither headers nor secret
    assert a["missing_address_rows"] == 2  # the url="" rows got the reserved address, values kept
    # B: simulate_agent_definition.api_key (0102 -> 0103 -> 0104)
    assert b["missing_ids"] == [] and b["mismatched_ids"] == []
    assert b["matched"] == b["rows"] == b["seeded"] == len(synthetic.agents())
    assert b["plaintext_columns_present"] is False and b.get("undecryptable", 0) == 0
    # C: agentcc_org_config leaves (0047, 0050, 0051)
    assert c["missing_ids"] == [] and c["mismatched"] == []
    vault = sum(1 for r in synthetic.org_configs() for leaf in r["leaves"] if leaf[3] == "vault")
    assert c["leaves"] == c["seeded_leaves"] == sum(len(r["leaves"]) for r in synthetic.org_configs())
    assert c["matched"] == c["leaves"] - vault  # every A-C leaf, by decryption or kept clear
    # MCP leaves: prism.0056 (outside A-C) removed them from every version; no
    # clear copy is left in the config. The vault copy is NOT read back.
    assert c["removed_from_config_by_0056"] == vault and c["vault_value_left_in_config_clear"] == 0
    h.record("step3-readback", {k: {f: v for f, v in back[k].items() if not f.endswith("ids") and f != "mismatched"} for k in back})
    print(f"QUAL step3 matched A={a['decrypted_matched']}/{a['seeded']} B={b['matched']}/{b['seeded']} C={c['matched']}/{c['seeded_leaves'] - vault} (+{vault} MCP leaves moved out by 0056, not read back)")
