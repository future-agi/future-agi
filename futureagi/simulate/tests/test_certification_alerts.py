"""Pure unit tests for certification Slack alert planning (no Django, no Slack SDK)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from simulate.services.certification_alerts import (
    AlertConfig,
    CampaignStats,
    PendingRow,
    plan_delivery,
)

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _stats(**overrides) -> CampaignStats:
    base = {
        "campaign_id": "camp-123",
        "suite_key": "production_agents_v2",
        "tier": "full",
        "deployment_id": "gke-release:abcd:snap-1",
        "cases_total": 20,
        "cases_completed": 5,
        "cases_failed": 1,
        "cases_canceled": 0,
    }
    base.update(overrides)
    return CampaignStats(**base)


def test_started_and_first_failure_sent_immediately():
    rows = [
        PendingRow(
            "r1",
            "campaign_started",
            None,
            None,
            T0,
            {"selection": {"lanes": ["oss_repos"]}},
        ),
        PendingRow(
            "r2",
            "blocking_failure",
            "strands_fastapi_mcp",
            "oss_repos",
            T0 + timedelta(seconds=30),
            {"failure_class": "environment", "code": "sandbox_timeout"},
        ),
    ]
    msgs, silent = plan_delivery(rows, _stats(), {}, None, T0 + timedelta(seconds=35))
    assert silent == ()
    assert [m.kind for m in msgs] == ["campaign_started", "first_failure"]
    assert "lanes=oss_repos" in msgs[0].text
    assert "strands_fastapi_mcp" in msgs[1].text
    assert "code=sandbox_timeout" in msgs[1].text


def test_subsequent_failure_held_within_digest_interval_then_flushed():
    rows = [
        PendingRow(
            "r3",
            "blocking_failure",
            "haystack_rag",
            "archive_agents",
            T0 + timedelta(minutes=2),
            {"failure_class": "target"},
        ),
        PendingRow(
            "r4",
            "blocking_failure",
            "llamaindex_rag",
            "archive_agents",
            T0 + timedelta(minutes=3),
            {"failure_class": "target"},
        ),
    ]
    stats = _stats(cases_failed=2, first_failure_already_sent=True)
    # Within 600s -> held
    msgs_held, silent = plan_delivery(rows, stats, {}, T0, T0 + timedelta(minutes=5))
    assert msgs_held == []
    assert silent == ()

    # At 600s -> single digest acknowledging both rows
    msgs_due, silent = plan_delivery(rows, stats, {}, T0, T0 + timedelta(minutes=10))
    assert len(msgs_due) == 1
    assert msgs_due[0].kind == "failure_digest"
    assert msgs_due[0].acknowledge_row_ids == ("r3", "r4")
    assert "count=2" in msgs_due[0].text


def test_storm_triggers_once_and_suppresses_later_digests():
    rows = [
        PendingRow(
            f"r{i}",
            "blocking_failure",
            f"case_{i}",
            "oss_repos",
            T0,
            {"failure_class": "environment"},
        )
        for i in range(6)
    ]
    stats = _stats(cases_completed=2, cases_failed=6, first_failure_already_sent=True)
    cfg = AlertConfig(
        digest_interval_seconds=600, storm_min_failures=5, storm_failure_ratio=0.5
    )
    msgs, silent = plan_delivery(
        rows, stats, {}, T0, T0 + timedelta(minutes=1), config=cfg
    )
    assert len(msgs) == 1
    assert msgs[0].kind == "storm"
    assert "STORM" in msgs[0].text
    assert len(msgs[0].acknowledge_row_ids) == 6
    assert silent == ()

    # After storm sent -> silently acknowledged until summary
    later = [
        PendingRow(
            "r99",
            "blocking_failure",
            "case_99",
            "oss_repos",
            T0,
            {"failure_class": "environment"},
        )
    ]
    msgs2, silent2 = plan_delivery(
        later,
        _stats(
            cases_completed=2,
            cases_failed=7,
            storm_already_sent=True,
            first_failure_already_sent=True,
        ),
        {},
        T0,
        T0 + timedelta(minutes=15),
        config=cfg,
    )
    assert msgs2 == []
    assert silent2 == ("r99",)


def test_quarantined_rows_silenced_and_summary_classifies_regressions_and_fixes():
    q_row = PendingRow(
        "rq",
        "blocking_failure",
        "livekit_front_desk",
        "voice_providers",
        T0,
        {"failure_class": "source"},
        quarantined=True,
    )
    summary_row = PendingRow(
        "rs",
        "campaign_completed",
        None,
        None,
        T0 + timedelta(minutes=30),
        {
            "state": "completed_with_failures",
            "duration_seconds": 1800,
            "harness_cost_usd": 4.25,
            "unpriced_turns": 2,
        },
    )
    stats = _stats(
        cases_completed=3,
        cases_failed=2,
        case_outcomes={
            "strands_fastapi_mcp": {
                "state": "failed",
                "lane": "oss_repos",
                "quarantined": False,
            },
            "haystack_rag": {
                "state": "failed",
                "lane": "archive_agents",
                "quarantined": False,
            },
            "python_chat_unpackaged": {
                "state": "completed",
                "lane": "archive_agents",
                "quarantined": False,
            },
            "livekit_front_desk": {
                "state": "failed",
                "lane": "voice_providers",
                "quarantined": True,
            },
            "website_url": {
                "state": "completed",
                "lane": "product_flows",
                "quarantined": True,
            },
        },
    )
    previous = {
        "strands_fastapi_mcp": "completed",
        "haystack_rag": "failed",
        "python_chat_unpackaged": "failed",
    }
    msgs, silent = plan_delivery(
        [q_row, summary_row], stats, previous, T0, T0 + timedelta(minutes=30)
    )
    assert silent == ("rq",)
    assert len(msgs) == 1
    text = msgs[0].text
    assert "new_regressions: strands_fastapi_mcp" in text
    assert "still_failing: haystack_rag" in text
    assert "fixed: python_chat_unpackaged" in text
    assert "quarantined_failed(1): livekit_front_desk" in text
    assert "fixed_remove_quarantine: website_url" in text
    assert "duration_s=1800" in text
    assert "cost_usd=4.25" in text


def test_rendered_text_never_leaks_planted_secret_in_unlisted_payload_fields():
    secret = "sk-planted-secret-value-999999999999"
    row = PendingRow(
        "r1",
        "blocking_failure",
        "strands_fastapi_mcp",
        "oss_repos",
        T0,
        {
            "failure_class": "configuration",
            "code": "agent_preflight_failed",
            "raw_error": f"Bearer {secret}",
            "detail": secret,
        },
    )
    msgs, _ = plan_delivery([row], _stats(), {}, None, T0)
    assert len(msgs) == 1
    assert secret not in msgs[0].text


def test_summary_for_quarantined_only_failure_reports_completed_and_zero_failed():
    summary_row = PendingRow(
        "rs",
        "campaign_completed",
        None,
        None,
        T0 + timedelta(minutes=10),
        {
            "state": "completed",
            "cases_total": 2,
            "cases_completed": 1,
            "cases_failed": 0,
            "cases_quarantined_failed": 1,
            "duration_seconds": 600,
            "harness_cost_usd": 0.5,
        },
    )
    stats = _stats(
        cases_total=2,
        cases_completed=1,
        cases_failed=0,
        case_outcomes={
            "strands_fastapi_mcp": {
                "state": "completed",
                "lane": "oss_repos",
                "quarantined": False,
            },
            "livekit_drive_thru": {
                "state": "failed",
                "lane": "voice_providers",
                "quarantined": True,
            },
        },
    )
    msgs, silent = plan_delivery(
        [summary_row], stats, {}, T0, T0 + timedelta(minutes=10)
    )
    assert silent == ()
    assert len(msgs) == 1
    text = msgs[0].text
    assert "state=completed " in text
    assert "passed=1 failed=0 " in text
    assert "quarantined_failed(1): livekit_drive_thru" in text


def test_summary_includes_non_blocking_authorization_expiring_warning():
    summary_row = PendingRow(
        "rs-exp",
        "campaign_completed",
        None,
        None,
        T0 + timedelta(minutes=10),
        {
            "state": "completed",
            "cases_total": 1,
            "cases_completed": 1,
            "cases_failed": 0,
            "authorization_expiring": ["website_url"],
        },
    )
    msgs, silent = plan_delivery(
        [summary_row],
        _stats(cases_total=1, cases_completed=1, cases_failed=0),
        {},
        T0,
        T0 + timedelta(minutes=10),
    )
    assert silent == ()
    assert len(msgs) == 1
    assert "authorization_expiring_60d: website_url" in msgs[0].text
