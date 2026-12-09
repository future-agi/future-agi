"""Step 4: one row whose ciphertext cannot be decrypted must make the
plaintext removal REFUSE with no partial removal, and the plaintext must
still be there after the refusal.

A (0077) and B (0103, which clears api_key) are guarded at TO. B's 0104 now
decrypts every row's ciphertext before it drops api_key and refuses on any
failure; its test, a strict xfail at 745fb5f2 (BLOCKER
simulate.0104_remove_agent_definition_api_key, see RESULT.md), is required to
pass.
"""

import pytest

from . import harness as h
from . import synthetic

pytestmark = h.requires_qual_env

A_0076 = "0076_encrypt_webhook_credentials"
A_0077 = "0077_remove_webhook_plaintext"
B_0102 = "0102_agent_definition_encrypted_api_key"
B_0103 = "0103_encrypt_agent_definition_api_key"
B_0104 = "0104_remove_agent_definition_api_key"


def _webhook(name):
    return synthetic.row_id("webhook", name)


def _second_batch_agent():
    # PostgreSQL orders uuid like the lowercase hex string: index 254 is in
    # 0103's second 250-row batch, so the first batch commits before it.
    return sorted(r["id"] for r in synthetic.agents())[254]


@pytest.mark.parametrize("damage", ["tampered", "missing"])
def test_0077_refuses_when_one_webhook_ciphertext_is_unreadable(damage):
    db = h.migrated_to("prism", A_0076, f"step4-a-{damage}")
    victim = _webhook("org-2-basic")
    if damage == "tampered":  # one bit flipped inside the Fernet token: HMAC fails
        changed = h.sql(db, "UPDATE agentcc_webhook SET encrypted_secret = "
                        "set_byte(encrypted_secret, 60, get_byte(encrypted_secret, 60) # 1) WHERE id = %s", [victim])
    else:  # the row's header ciphertext is gone (no key material for that row)
        changed = h.sql(db, "UPDATE agentcc_webhook SET encrypted_headers = NULL WHERE id = %s", [victim])
    assert changed == 1
    out = h.manage(h.TO_TREE, db, "migrate", "-v", "2", name=f"step4-a-{damage}-migrate")
    assert not out.ok, "0077 removed the webhook plaintext although one row cannot be decrypted"
    assert out.says(h.REFUSAL_A)
    assert h.last_started(out.output) == f"prism.{A_0077}"
    assert A_0077 not in h.applied(db, "prism")
    assert {"headers", "secret"} <= h.columns(db, "agentcc_webhook")
    back = h.readback(db, f"step4-a-{damage}-readback", chains="A")["A"]
    assert back["plaintext_columns_present"] is True
    assert back["plaintext_matched"] == back["rows"] == back["seeded"] == len(synthetic.webhooks())
    assert back["plaintext_mismatched_ids"] == []
    assert back["mismatched_ids"] == []  # every row readable (the victim from its kept plaintext)
    assert back["ciphertext_not_current_ids"] == [victim]  # only the damaged copy
    assert back["decrypted_matched"] == back["seeded"] - 1
    h.record(f"step4-a-{damage}", {"refused_at": h.last_started(out.output), "exit": out.code,
                                   "plaintext_matched": back["plaintext_matched"], "seeded": back["seeded"],
                                   "unreadable_row": victim})
    print(f"QUAL step4 A {damage}: refused at {h.last_started(out.output)}; plaintext kept {back['plaintext_matched']}/{back['seeded']}")


def test_0103_refuses_when_one_agent_ciphertext_needs_a_missing_key():
    db = h.migrated_to("simulate", B_0102, "step4-b-0103")
    victim = _second_batch_agent()
    other_key = h.fernet_key()  # a key this deployment does not have
    from cryptography.fernet import Fernet

    foreign = "enc::" + Fernet(other_key.encode()).encrypt(b'{"v": "unrelated"}').decode()
    assert h.sql(db, "UPDATE simulate_agent_definition SET encrypted_api_key = %s WHERE id = %s",
                 [foreign, victim]) == 1
    out = h.manage(h.TO_TREE, db, "migrate", "simulate", "-v", "2", name="step4-b-0103-migrate")
    assert not out.ok, "0103 cleared api_key although one row's ciphertext cannot be decrypted"
    assert out.says(h.REFUSAL_B_0103)
    assert h.last_started(out.output) == f"simulate.{B_0103}"
    assert B_0103 not in h.applied(db, "simulate") and B_0104 not in h.applied(db, "simulate")
    assert "api_key" in h.columns(db, "simulate_agent_definition")
    back = h.readback(db, "step4-b-0103-readback", chains="B")["B"]
    # No row lost: each reads back exactly, from ciphertext (first, committed
    # batch) or from its kept plaintext (the refused batch).
    assert back["mismatched_ids"] == [] and back["missing_ids"] == []
    assert back["matched"] == back["rows"] == back["seeded"] == len(synthetic.agents())
    rows = h.sql(db, "SELECT api_key FROM simulate_agent_definition WHERE id = %s", [victim])
    assert rows[0][0] not in (None, "")  # the victim's plaintext is still there
    # Batch boundary: the first 250 rows (uuid order) committed - plaintext
    # cleared, each verified; the refused second batch kept every plaintext.
    ordered = sorted(synthetic.agents(), key=lambda r: r["id"])
    state = dict((str(i), (k, e)) for i, k, e in h.sql(
        db, "SELECT id, api_key, encrypted_api_key FROM simulate_agent_definition"))
    first = [r for r in ordered[:250] if r["api_key"] not in (None, "")]
    rest = [r for r in ordered[250:] if r["api_key"] not in (None, "")]
    assert all(state[r["id"]][0] is None and state[r["id"]][1] for r in first)
    assert all(state[r["id"]][0] == r["api_key"] for r in rest)
    h.record("step4-b-0103", {"refused_at": h.last_started(out.output), "exit": out.code,
                              "rows_cleared_in_committed_batch": len(first), "rows_kept_in_refused_batch": len(rest),
                              "rows_plaintext_kept": back["plaintext_rows"], "matched": back["matched"],
                              "seeded": back["seeded"], "unreadable_row": victim})
    print(f"QUAL step4 B 0103: refused at {h.last_started(out.output)}; matched {back['matched']}/{back['seeded']}; plaintext kept {back['plaintext_rows']}")


def test_0104_refuses_when_one_agent_ciphertext_is_unreadable():
    db = h.migrated_to("simulate", B_0103, "step4-b-0104")
    victim = synthetic.row_id("agent", "org-2-basic")
    if h.sql(db, "UPDATE simulate_agent_definition SET encrypted_api_key = "
             "overlay(encrypted_api_key placing 'AAAA' from 40 for 4) WHERE id = %s", [victim]) != 1:
        raise RuntimeError("setup: the victim row was not damaged")  # not absorbed by the xfail
    pre = h.readback(db, "step4-b-0104-before", chains="B")["B"]
    cols = ["id", "api_key", "encrypted_api_key"]
    digest_before = h.table_digest(db, "simulate_agent_definition", cols)
    if pre["mismatched_ids"] != [victim] or pre.get("undecryptable", 0) != 1:
        raise RuntimeError("setup: exactly the victim must be unreadable before 0104")
    out = h.manage(h.TO_TREE, db, "migrate", "simulate", B_0104, "-v", "2", name="step4-b-0104-migrate")
    back = h.readback(db, "step4-b-0104-readback", chains="B")["B"]
    applied = B_0104 in h.applied(db, "simulate")
    h.record("step4-b-0104", {"exit": out.code, "applied_0104": applied,
                              "api_key_column_present": "api_key" in h.columns(db, "simulate_agent_definition"),
                              "unreadable_rows": back.get("undecryptable", 0), "matched": back["matched"],
                              "seeded": back["seeded"], "unreadable_row": victim})
    print(f"QUAL step4 B 0104: exit={out.code} applied={applied} unreadable={back.get('undecryptable', 0)}")
    # Required: 0104 refuses, leaves the schema and ledger as they were and
    # loses nothing more than the damage it was handed.
    assert not out.ok, "0104 dropped api_key although one row's ciphertext cannot be decrypted"
    assert not applied and "api_key" in h.columns(db, "simulate_agent_definition")
    assert back["mismatched_ids"] == pre["mismatched_ids"]
    # Every row, both key columns, byte for byte as before the refused run.
    assert h.table_digest(db, "simulate_agent_definition", cols) == digest_before
    assert out.says(h.REFUSAL_B_0104_UNREADABLE)
    assert h.last_started(out.output) == f"simulate.{B_0104}"
