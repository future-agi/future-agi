"""Step 2: FROM -> TO in ONE ``manage.py migrate`` run on the seeded database;
the plan and every migration's duration are recorded."""

from . import harness as h

pytestmark = h.requires_qual_env

CHAINS = {
    "A": ["prism.0075_webhook_credential_columns", "prism.0076_encrypt_webhook_credentials",
          "prism.0077_remove_webhook_plaintext", "prism.0078_merge_w11_webhook_credentials",
          "prism.0079_merge_r8c_revocation_webhooks", "prism.0086_merge_dispatch_claim_webhook_at_rest"],
    "B": ["simulate.0102_agent_definition_encrypted_api_key", "simulate.0103_encrypt_agent_definition_api_key",
          "simulate.0104_remove_agent_definition_api_key", "simulate.0105_merge_api_key_at_rest_tenant_lineage",
          "simulate.0106_merge_c25_credentials_agent_fix_notes"],
    "C": ["prism.0047_encrypt_org_config_secrets", "prism.0050_encrypt_org_config_secret_aliases",
          "prism.0051_encrypt_alert_channel_urls"],
}


def test_from_to_upgrade_in_one_run_records_plan_and_durations():
    db = h.to_upgraded()
    state = h.state_payload(db)
    plan_text = (h.log_dir() / "step2-plan.log").read_text(errors="replace")
    plan = h.re.findall(r"(?m)^([a-z_0-9]+\.[0-9]{4}_\S+)$", plan_text)
    # durations re-read from the one run's own log (counts and names only)
    timed_list = h.durations((h.log_dir() / "step2-migrate.log").read_text(errors="replace"))
    timed = dict(timed_list)
    order = [name for name, _ in timed_list]
    assert all(secs is not None for _, secs in timed_list), [n for n, s in timed_list if s is None]
    for chain, names in CHAINS.items():
        for name in names:
            assert name in timed, f"{name} did not run in the one FROM -> TO migrate"
            assert timed[name] is not None
        # each chain ran in dependency order
        assert [order.index(n) for n in names[:3]] == sorted(order.index(n) for n in names[:3])
    # the plan names exactly the migrations the one run applied, in order
    assert plan == order and len(order) == len(set(order)) > 0
    slow = sorted((n, s) for n, s in timed.items() if s is not None and s > 60)
    h.record("step2-upgrade", {
        "migrations_applied": len(order), "plan_entries": len(plan), "total_seconds": round(state["seconds"], 1),
        "durations": timed_list, "over_60s": slow,
        "chains": {c: {n: timed[n] for n in names} for c, names in CHAINS.items()},
    })
    print(f"QUAL step2 applied={len(order)} plan={len(plan)} total={state['seconds']:.0f}s over60s={len(slow)}")
