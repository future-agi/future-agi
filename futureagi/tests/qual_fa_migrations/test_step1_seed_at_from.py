"""Step 1: an empty Postgres migrated to FROM (v1.59.1), seeded through FROM's
own models with synthetic secrets for chains A, B and C."""

import subprocess

from . import harness as h
from . import synthetic

pytestmark = h.requires_qual_env


def test_from_tree_is_v1_59_1():
    head = subprocess.run(["git", "-C", h.FROM_TREE, "rev-parse", "HEAD"], capture_output=True, text=True)
    # Without git in the runner, the launcher states the checkout's sha.
    sha = head.stdout.strip() if head.returncode == 0 else h.os.environ.get("QUAL_FROM_TREE_SHA", "")
    assert sha == h.FROM_SHA


def test_seed_through_from_models_reads_back_exactly():
    db = h.from_seeded()
    state = h.state_payload(db)
    seed, check = state["seed"], state["check"]
    assert seed == {
        "webhooks": len(synthetic.webhooks()),
        "agent_definitions": len(synthetic.agents()),
        "org_configs": len(synthetic.org_configs()),
        "org_config_leaves": sum(len(r["leaves"]) for r in synthetic.org_configs()),
        "organizations": 2,
    }
    # Every seeded value is stored exactly as seeded at FROM (plaintext).
    assert check["A"]["plaintext_matched"] == check["A"]["seeded"] == len(synthetic.webhooks())
    assert check["A"]["encrypted_columns_present"] is False
    assert check["B"]["matched"] == check["B"]["seeded"] == len(synthetic.agents())
    assert check["B"]["plaintext_exact"] == check["B"]["seeded"]  # NULL stays NULL, "" stays ""
    assert check["B"]["encrypted_columns_present"] is False
    assert check["C"]["matched"] == check["C"]["seeded_leaves"] == check["C"]["leaves"]
    assert not check["A"]["mismatched_ids"] and not check["B"]["mismatched_ids"] and not check["C"]["mismatched"]
    # Edge cases present, both tenants.
    # Edge cases present, both tenants (booleans only: a failure shows no value).
    hooks = synthetic.webhooks()
    both_orgs = {r["org"] for r in hooks} == set(synthetic.ORGS)
    hook_edges = any(r["secret"] == "" for r in hooks) and any(len(r["secret"]) == synthetic.SECRET_MAX for r in hooks)
    keys = [r["api_key"] for r in synthetic.agents()]
    key_edges = None in keys and "" in keys and any(k and len(k) == synthetic.SECRET_MAX for k in keys)
    assert both_orgs and hook_edges and key_edges
    h.record("step1-seed", {"seed": seed, "from_readback": {c: {k: v for k, v in check[c].items() if not k.endswith("ids") and k != "mismatched"} for c in check}})
    print(f"QUAL step1 seeded: A={seed['webhooks']} B={seed['agent_definitions']} C={seed['org_configs']} rows/{seed['org_config_leaves']} leaves")
