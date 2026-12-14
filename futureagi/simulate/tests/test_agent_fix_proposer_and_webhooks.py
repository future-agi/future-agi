"""Unit tests for Epoch proposer_model selection/enforcement and team webhook events."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from simulate.models import AgentFixCandidate, AgentFixRun
from simulate.pydantic_schemas.agent_fix import FixRequest
from simulate.serializers.agent_fix import (
    AgentFixIssueRunSerializer,
    AgentFixLaunchOptionsSerializer,
    AgentFixLaunchSerializer,
    AgentFixRunSerializer,
)
from simulate.services import agent_fix_models, agent_fix_notify
from simulate.services.hosted_harness import HostedHarnessError
from webhooks.api_samples import sample_event
from webhooks.api_views import SCHEMAS, catalog
from webhooks.core import fanout
from webhooks.core.payloads import variant_body
from webhooks.models import Event
from webhooks.tests.factories import make_endpoint, use_test_keys


def _schema_registry():
    docs = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(SCHEMAS.glob("*.json"))
    ]
    registry = Registry().with_resources(
        (doc["$id"], Resource.from_contents(doc, default_specification=DRAFT202012))
        for doc in docs
    )
    by_id = {doc["$id"]: doc for doc in docs}
    return registry, by_id


@override_settings(
    AGENT_FIX_ENGINE_MODELS=[
        "anthropic/claude-sonnet-5.5",
        "openai/gpt-6.1-sol",
    ]
)
def test_launch_serializers_validate_proposer_model():
    base_payload = {
        "source_run_id": str(uuid4()),
        "target_scenario_keys": ["case-1"],
        "protected_scenario_keys": [],
        "surfaces": ["prompt"],
        "locked_paths": [],
        "budget_credits": 500,
        "proposer_model": "openai/gpt-6.1-sol",
    }
    ok = AgentFixLaunchSerializer(data=base_payload)
    assert ok.is_valid(), ok.errors
    assert ok.validated_data["proposer_model"] == "openai/gpt-6.1-sol"

    bad = AgentFixLaunchSerializer(
        data={**base_payload, "proposer_model": "unknown/not-in-list"}
    )
    assert not bad.is_valid()
    assert "proposer_model" in bad.errors
    msg = str(bad.errors["proposer_model"][0])
    assert "anthropic/claude-sonnet-5.5" in msg
    assert "openai/gpt-6.1-sol" in msg

    issue_payload = {
        "case_ids": [str(uuid4())],
        "surfaces": ["prompt"],
        "locked_paths": [],
        "budget_credits": 500,
        "proposer_model": "anthropic/claude-sonnet-5.5",
    }
    issue_ok = AgentFixIssueRunSerializer(data=issue_payload)
    assert issue_ok.is_valid(), issue_ok.errors
    assert issue_ok.validated_data["proposer_model"] == "anthropic/claude-sonnet-5.5"

    issue_bad = AgentFixIssueRunSerializer(
        data={**issue_payload, "proposer_model": "invalid/model"}
    )
    assert not issue_bad.is_valid()
    assert "proposer_model" in issue_bad.errors


def test_run_and_launch_options_serializers_include_proposer_and_engine_models():
    req = FixRequest(
        target_scenario_keys=["k1"],
        failing_sub_goals=["g1"],
        surfaces=["prompt"],
        budget_usd=5.0,
        max_minutes=30,
        proposer_model="openai/gpt-6.1-sol",
    )
    assert req.proposer_model == "openai/gpt-6.1-sol"
    assert "proposer_model" in AgentFixRunSerializer().fields
    assert "engine_models" in AgentFixLaunchOptionsSerializer().fields


@override_settings(
    AGENT_FIX_ENGINE_MODELS=[
        "anthropic/claude-sonnet-5.5",
        "openai/gpt-6.1-sol",
    ]
)
def test_reserve_call_does_not_lock_engine_to_proposer_model():
    # The engine calls several models (planner, coder, reviewer, backups); a chosen
    # proposer must not refuse the others, or every Epoch with a proposer fails.
    fix_run = SimpleNamespace(
        id=uuid4(),
        request={"proposer_model": "openai/gpt-6.1-sol", "budget_usd": 5.0},
        engine_notes={},
    )
    body = json.dumps(
        {"model": "anthropic/claude-sonnet-5.5", "messages": [], "stream": True}
    ).encode()
    with pytest.raises(HostedHarnessError) as exc:
        agent_fix_models._reserve_call(fix_run, body)
    # Past the model checks: the next check (no streaming) is the one that refuses.
    assert exc.value.code == "fix_model_stream_unsupported"
    assert exc.value.status_code == 400


@override_settings(
    FRONTEND_BASE_URL="https://app.futureagi.test",
    BASE_URL="https://api.futureagi.test",
)
def test_epoch_webhook_catalog_samples_schemas_and_fanout():
    catalog.cache_clear()
    cat = catalog()
    types = {row["type"]: row for row in cat["results"]}
    assert "epoch.*" in cat["groups"]
    assert "urn:futureagi:webhooks:v1:epoch" in cat["shared_schemas"]
    registry, by_id = _schema_registry()

    org_id = str(uuid4())
    ws_id = str(uuid4())
    for event_type in (
        "epoch.completed",
        "epoch.ready_for_review",
        "epoch.failed",
    ):
        assert event_type in types
        assert types[event_type]["group"] == "epoch.*"
        assert "environment_ids" in types[event_type]["filters"]

        s = sample_event(
            event_type,
            organization_id=org_id,
            workspace_id=ws_id,
            test=False,
        )
        raw = variant_body(
            event_id=s["id"],
            type_=event_type,
            timestamp=s["timestamp"],
            organization_id=org_id,
            workspace_id=ws_id,
            data=s["data"],
            builder_input=None,
            variant={"payload_mode": "thin", "include_people_names": True},
            test=False,
        )
        doc = json.loads(raw.decode("utf-8"))
        validator = Draft202012Validator(
            by_id[f"urn:futureagi:webhooks:v1:{event_type}"],
            registry=registry,
            format_checker=Draft202012Validator.FORMAT_CHECKER,
        )
        errors = list(validator.iter_errors(doc))
        assert errors == [], f"Schema errors for {event_type}: {errors}"

        env_id = s["data"]["environment"]["id"]
        facts = {
            "type": event_type,
            "workspace_id": ws_id,
            "test": False,
            "test_endpoint_id": None,
            **fanout.facts_from_data(event_type, s["data"]),
        }
        ep_wildcard = {
            "id": "whep_1",
            "workspace_id": ws_id,
            "subscriptions": [{"event_type": "epoch.*", "filters": {}}],
        }
        assert fanout.match(ep_wildcard, facts).deliver is True

        ep_filtered_match = {
            "id": "whep_2",
            "workspace_id": ws_id,
            "subscriptions": [
                {
                    "event_type": event_type,
                    "filters": {"environment_ids": [env_id]},
                }
            ],
        }
        assert fanout.match(ep_filtered_match, facts).deliver is True

        ep_filtered_miss = {
            "id": "whep_3",
            "workspace_id": ws_id,
            "subscriptions": [
                {
                    "event_type": event_type,
                    "filters": {"environment_ids": [str(uuid4())]},
                }
            ],
        }
        assert fanout.match(ep_filtered_miss, facts).deliver is False


@override_settings(FRONTEND_BASE_URL="https://app.futureagi.test")
def test_notify_fix_run_completed_publishes_webhooks_without_email_subscribers():
    now = timezone.now()
    env_id = uuid4()
    org_id = uuid4()
    ws_id = uuid4()

    def _make_run(state, has_winner):
        candidates = MagicMock()
        candidates.all.return_value = (
            [SimpleNamespace(outcome=AgentFixCandidate.Outcome.WINNER)]
            if has_winner
            else []
        )
        return SimpleNamespace(
            id=uuid4(),
            state=state,
            notify_user_ids=[],
            organization_id=org_id,
            workspace_id=ws_id,
            environment_id=env_id,
            environment=SimpleNamespace(id=env_id, name="Support Env"),
            base_agent_version_id=None,
            base_agent_version=None,
            created_at=now,
            updated_at=now,
            request={"proposer_model": "openai/gpt-6.1-sol"},
            candidates=candidates,
        )

    for state, has_winner, expected_types in (
        (
            AgentFixRun.State.READY,
            True,
            ["epoch.completed", "epoch.ready_for_review"],
        ),
        (AgentFixRun.State.FAILED, False, ["epoch.failed"]),
    ):
        run = _make_run(state, has_winner)
        qs = MagicMock()
        qs.select_related.return_value.prefetch_related.return_value.filter.return_value.first.return_value = run
        qs.filter.return_value.count.return_value = 3
        qs.filter.return_value.exclude.return_value.update.return_value = 1

        published = []
        with (
            patch.object(agent_fix_notify.AgentFixRun, "no_workspace_objects", qs),
            patch.object(
                agent_fix_notify, "environment_name", return_value="Support Env"
            ),
            patch.object(agent_fix_notify.transaction, "atomic"),
            patch.object(
                agent_fix_notify,
                "publish_webhook",
                side_effect=lambda published=published, **kw: published.append(kw),
            ),
            patch.object(agent_fix_notify, "email_helper") as mock_email,
        ):
            sent = agent_fix_notify.notify_fix_run_completed(run.id)

        assert sent == 0
        mock_email.assert_not_called()
        assert [p["type"] for p in published] == expected_types
        for p in published:
            assert p["organization_id"] == org_id
            assert p["workspace_id"] == ws_id
            assert p["data"]["epoch"]["proposer_model"] == "openai/gpt-6.1-sol"
            assert p["data"]["links"]["epoch"] == (
                f"https://app.futureagi.test/dashboard/simulate/environments/{env_id}/improvements/{run.id}"
            )


@pytest.mark.django_db
@override_settings(FRONTEND_BASE_URL="https://app.futureagi.test")
def test_continued_epoch_publishes_its_new_outcome(
    organization, workspace, monkeypatch
):
    # Continuing an Epoch clears notified_at and bumps resume_segment; its new outcome
    # must be a new event, not a SourceKeyConflict against the first segment's.
    use_test_keys(monkeypatch)
    make_endpoint(organization, workspace, event_types=("epoch.*",), owner=None)
    run = SimpleNamespace(
        id=uuid4(),
        state=AgentFixRun.State.FAILED,
        organization_id=organization.id,
        workspace_id=workspace.id,
        environment_id=uuid4(),
        updated_at=timezone.now(),
        request={},
        engine_notes={},
    )

    def finish(summary):
        agent_fix_notify._publish_epoch_webhooks(
            run,
            number=1,
            status_label="Failed",
            summary=summary,
            has_winner=False,
            env_name="Support Env",
            agent_name="",
        )

    finish("first segment failed")
    run.engine_notes = {"resume_segment": 1}
    run.updated_at = timezone.now()
    finish("continuation failed again")

    events = list(
        Event.objects.filter(
            organization_id=organization.id, subject_id=str(run.id)
        ).order_by("occurred_at")
    )
    assert [e.type for e in events] == ["epoch.failed", "epoch.failed"]
    assert [e.data["epoch"]["summary"] for e in events] == [
        "first segment failed",
        "continuation failed again",
    ]
    assert len({e.source_key for e in events}) == 2
