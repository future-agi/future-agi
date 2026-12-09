"""Webhook and add-tags automation actions on the shared rule engine."""

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AutomationRule,
    AutomationRuleReceipt,
)
from model_hub.utils.annotation_queue_helpers import evaluate_rule
from tfc.utils.ssrf_guard import SsrfBlocked
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

SECRET = "s3cret-signing-key-0123456789"
URL = "https://hooks.example.com/futureagi"
ACTIONS = "model_hub.services.automation_actions"


@pytest.fixture
def world(organization, workspace, user):
    project = Project.no_workspace_objects.create(
        name="Automation source",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        user=user,
    )
    return SimpleNamespace(
        project=project,
        user=user,
        workspace=workspace,
        organization=organization,
        scope={"filter": [], "scope": {"project_id": str(project.pk)}},
    )


def api(world, method, data=None, pk=None):
    from model_hub.views.project_automation import ProjectAutomationRuleViewSet

    action = {"post": "create", "get": "list", "patch": "partial_update"}[method]
    req = getattr(APIRequestFactory(), method)("/", data or {}, format="json")
    force_authenticate(req, user=world.user)
    req.organization = world.organization
    req.workspace = world.workspace
    kwargs = {"project_id": str(world.project.pk)}
    if pk:
        kwargs["pk"] = str(pk)
    with patch(
        "model_hub.views.project_automation.automation_rule_entitlement_check",
        return_value=None,
    ):
        return ProjectAutomationRuleViewSet.as_view({method: action})(req, **kwargs)


def webhook_payload(world, **overrides):
    return {
        "name": "Notify on match",
        "destination": "webhook",
        "source_type": "trace",
        "webhook_url": URL,
        "webhook_secret": SECRET,
        "conditions": world.scope,
        **overrides,
    }


def tags_payload(world, **overrides):
    return {
        "name": "Tag matches",
        "destination": "add_tags",
        "source_type": "trace",
        "action_config": {"tags": ["needs-review", " needs-review ", "slow"]},
        "conditions": world.scope,
        **overrides,
    }


def make_webhook_rule(world, *, include_io=False, rate_limit=100, **overrides):
    from model_hub.services.key_at_rest import encrypt

    return AutomationRule.no_workspace_objects.create(
        name="Webhook rule",
        destination="webhook",
        source_type="trace",
        project=world.project,
        organization=world.organization,
        created_by=world.user,
        conditions=world.scope,
        webhook_url=URL,
        webhook_secret=encrypt(SECRET),
        action_config={"include_io": include_io, "rate_limit_per_hour": rate_limit},
        **overrides,
    )


def make_tags_rule(world, tags=("needs-review",)):
    return AutomationRule.no_workspace_objects.create(
        name="Tag rule",
        destination="add_tags",
        source_type="trace",
        project=world.project,
        organization=world.organization,
        created_by=world.user,
        conditions=world.scope,
        action_config={"tags": list(tags)},
    )


def summaries(ids, include_io):
    out = {}
    for sid in ids:
        out[sid] = {
            "trace_id": sid,
            "span_id": f"root-{sid}",
            "name": "agent run",
            "status": "OK",
            "start_time": "2026-11-19T00:00:00+00:00",
            "latency_ms": 12,
        }
        if include_io:
            out[sid].update(input="secret prompt", output="secret answer")
    return out


def run(rule, ids, **extra):
    """Evaluate with the trace selector and summary read stubbed at their seams."""
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            return_value=SimpleNamespace(ids=ids, total_matching=len(ids)),
        ),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(
            f"{ACTIONS}.load_source_summaries",
            side_effect=lambda rule, project, ids, include_io: summaries(
                ids, include_io
            ),
        ),
        patch(f"{ACTIONS}._sleep") as sleep,
    ):
        result = evaluate_rule(rule, user=rule.created_by)
    return result, sleep


def expected_signature(call):
    headers = call.kwargs["headers"]
    parts = dict(
        item.split("=", 1) for item in headers["X-FutureAGI-Signature"].split(",")
    )
    body = json.dumps(call.kwargs["json"], allow_nan=False).encode()
    digest = hmac.new(
        SECRET.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return parts["v1"], digest


# --------------------------------------------------------------------- API


def test_create_webhook_rule_encrypts_and_never_returns_secret(world):
    response = api(world, "post", webhook_payload(world))
    assert response.status_code == 201, response.data
    assert "webhook_secret" not in response.data
    assert SECRET not in json.dumps(response.data, default=str)
    assert response.data["has_webhook_secret"] is True
    rule = AutomationRule.no_workspace_objects.get(pk=response.data["id"])
    assert rule.queue_id is None and rule.project_id == world.project.pk
    assert rule.webhook_secret and SECRET not in rule.webhook_secret
    from model_hub.services.key_at_rest import reveal

    assert reveal(rule.webhook_secret, "automation webhook secret") == SECRET


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.com/x",
        "https://127.0.0.1/x",
        "https://10.0.0.5/x",
        "https://169.254.169.254/latest",
        "https://user:pw@hooks.example.com/x",
        "not a url",
    ],
)
def test_webhook_url_must_be_public_https(world, url):
    response = api(world, "post", webhook_payload(world, webhook_url=url))
    assert response.status_code == 400
    assert not AutomationRule.no_workspace_objects.exists()


def test_webhook_requires_secret(world):
    payload = webhook_payload(world)
    payload.pop("webhook_secret")
    assert api(world, "post", payload).status_code == 400


@pytest.mark.parametrize("limit", [0, 100001, "many"])
def test_webhook_rate_limit_is_bounded(world, limit):
    response = api(
        world,
        "post",
        webhook_payload(world, action_config={"rate_limit_per_hour": limit}),
    )
    assert response.status_code == 400


def test_patch_keeps_secret_when_omitted(world):
    created = api(world, "post", webhook_payload(world)).data
    response = api(world, "patch", {"name": "Renamed"}, pk=created["id"])
    assert response.status_code == 200, response.data
    rule = AutomationRule.no_workspace_objects.get(pk=created["id"])
    from model_hub.services.key_at_rest import reveal

    assert reveal(rule.webhook_secret, "automation webhook secret") == SECRET


def test_create_add_tags_rule_normalizes_tags(world):
    response = api(world, "post", tags_payload(world))
    assert response.status_code == 201, response.data
    rule = AutomationRule.no_workspace_objects.get(pk=response.data["id"])
    assert rule.action_config["tags"] == ["needs-review", "slow"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"action_config": {"tags": []}},
        {"action_config": {"tags": [""]}},
        {"action_config": {"tags": ["x" * 101]}},
        {"action_config": {"tags": [f"t{i}" for i in range(21)]}},
        {"source_type": "observation_span"},
        {"webhook_url": URL},
    ],
)
def test_add_tags_validation(world, overrides):
    assert api(world, "post", tags_payload(world, **overrides)).status_code == 400


def test_queue_rule_rejects_action_fields(world):
    from model_hub.serializers.annotation_queues import AutomationRuleSerializer

    queue = AnnotationQueue.no_workspace_objects.create(
        name="Queue",
        project=world.project,
        organization=world.organization,
        workspace=world.workspace,
        created_by=world.user,
    )
    req = SimpleNamespace(
        user=world.user, organization=world.organization, workspace=world.workspace
    )
    serializer = AutomationRuleSerializer(
        data={
            "name": "Queue rule",
            "queue": str(queue.pk),
            "source_type": "trace",
            "conditions": world.scope,
            "webhook_url": URL,
        },
        context={
            "request": req,
            "view": SimpleNamespace(kwargs={"queue_id": str(queue.pk)}),
        },
    )
    assert not serializer.is_valid()


# ----------------------------------------------------------------- webhook


def test_webhook_delivers_signed_minimal_payload_once(world):
    rule = make_webhook_rule(world)
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    with patch(f"{ACTIONS}.post_webhook") as post:
        result, _ = run(rule, ids)
    assert result["added"] == 2, result
    assert post.call_count == 2
    for call in post.call_args_list:
        assert call.args[0] == URL
        assert 0 < call.kwargs["timeout"] <= 15
        sent, digest = expected_signature(call)
        assert hmac.compare_digest(sent, digest)
        body = call.kwargs["json"]
        assert body["rule"]["id"] == str(rule.pk)
        assert body["project"]["id"] == str(world.project.pk)
        assert body["source_type"] == "trace"
        assert body["source_id"] in ids
        assert body["summary"]["name"] == "agent run"
        assert "input" not in json.dumps(body) and "secret prompt" not in json.dumps(
            body
        )
        assert call.kwargs["headers"]["X-FutureAGI-Delivery"]
        assert SECRET not in json.dumps(call.kwargs, default=str)
    assert AutomationRuleReceipt.objects.filter(rule=rule).count() == 2
    rule.refresh_from_db()
    assert rule.routed_count == 2
    with patch(f"{ACTIONS}.post_webhook") as again:
        result, _ = run(rule, ids)
    assert again.call_count == 0
    assert result["added"] == 0


def test_webhook_retries_with_backoff_then_succeeds(world):
    rule = make_webhook_rule(world)
    ids = [str(uuid.uuid4())]
    with patch(
        f"{ACTIONS}.post_webhook",
        side_effect=[ValueError("503"), TimeoutError(), None],
    ) as post:
        result, sleep = run(rule, ids)
    assert post.call_count == 3
    delays = [call.args[0] for call in sleep.call_args_list]
    assert len(delays) == 2 and delays[0] > 0 and delays[1] > delays[0]
    assert result["added"] == 1
    assert AutomationRuleReceipt.objects.filter(rule=rule).count() == 1


def test_webhook_exhausted_retries_leave_item_for_next_run(world):
    rule = make_webhook_rule(world)
    ids = [str(uuid.uuid4())]
    with patch(f"{ACTIONS}.post_webhook", side_effect=ValueError("down")) as post:
        result, _ = run(rule, ids)
    assert post.call_count == 3
    assert result["added"] == 0
    assert result["failed"] == 1
    assert "down" not in json.dumps(result)
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
    with patch(f"{ACTIONS}.post_webhook") as post:
        result, _ = run(rule, ids)
    assert post.call_count == 1 and result["added"] == 1


def test_webhook_ssrf_refusal_is_not_retried(world):
    rule = make_webhook_rule(world)
    with patch(
        f"{ACTIONS}.post_webhook", side_effect=SsrfBlocked("private address")
    ) as post:
        result, sleep = run(rule, [str(uuid.uuid4())])
    assert post.call_count == 1
    assert sleep.call_count == 0
    assert result["added"] == 0
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()


def test_webhook_includes_io_only_when_allowed_and_project_unredacted(world):
    rule = make_webhook_rule(world, include_io=True)
    with patch(f"{ACTIONS}.post_webhook") as post:
        run(rule, [str(uuid.uuid4())])
    body = post.call_args.kwargs["json"]
    assert body["input"] == "secret prompt" and body["output"] == "secret answer"


@pytest.mark.parametrize("mode", ["hide_io", "mask_pii"])
def test_webhook_omits_io_under_project_privacy_policy(world, mode):
    world.project.metadata = {
        **(world.project.metadata or {}),
        "pii_redaction_enabled": True,
        "pii_redaction_mode": mode,
    }
    world.project.save(update_fields=["metadata"])
    rule = make_webhook_rule(world, include_io=True)
    with patch(f"{ACTIONS}.post_webhook") as post:
        run(rule, [str(uuid.uuid4())])
    body = json.dumps(post.call_args.kwargs["json"])
    assert "secret prompt" not in body and "secret answer" not in body


def test_webhook_rate_cap_defers_excess_items(world):
    rule = make_webhook_rule(world, rate_limit=2)
    ids = [str(uuid.uuid4()) for _ in range(3)]
    with patch(f"{ACTIONS}.post_webhook") as post:
        result, _ = run(rule, ids)
    assert post.call_count == 2
    assert result["added"] == 2 and result["deferred"] == 1
    with patch(f"{ACTIONS}.post_webhook") as post:
        result, _ = run(rule, ids)
    # The hourly cap counts this rule's recent receipts.
    assert post.call_count == 0 and result["deferred"] == 1


def test_webhook_failure_logs_no_url_or_secret(world):
    rule = make_webhook_rule(world)
    with (
        patch(f"{ACTIONS}.post_webhook", side_effect=ValueError(URL)),
        patch(f"{ACTIONS}.logger") as log,
    ):
        run(rule, [str(uuid.uuid4())])
    logged = json.dumps([str(c) for c in log.mock_calls])
    assert URL not in logged and SECRET not in logged


def test_load_source_summaries_reads_roots_without_io_by_default(world):
    from model_hub.services import automation_actions

    rule = make_webhook_rule(world)
    root = SimpleNamespace(
        id="span-1",
        trace_id="trace-1",
        name="agent",
        status="OK",
        start_time=None,
        latency_ms=7,
        input="prompt",
        output="answer",
    )
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader.roots_by_trace_ids.return_value = [root]
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        out = automation_actions.load_source_summaries(
            rule, world.project, ["trace-1"], include_io=False
        )
    assert out["trace-1"]["name"] == "agent"
    assert "input" not in out["trace-1"] and "output" not in out["trace-1"]
    kwargs = reader.roots_by_trace_ids.call_args.kwargs
    assert kwargs["project_id"] == str(world.project.pk)
    assert kwargs["org_id"] == str(world.organization.pk)


# ---------------------------------------------------------------- add_tags


def test_add_tags_uses_collector_tag_path_and_receipts(world):
    rule = make_tags_rule(world, tags=("needs-review", "slow"))
    ids = [str(uuid.uuid4())]
    with (
        patch(
            "tracer.services.trace_tags.read_collector_trace_tags",
            return_value=["existing", "slow"],
        ),
        patch(
            "tracer.services.trace_tags.update_collector_trace_tags",
            return_value={"id": ids[0], "tags": []},
        ) as update,
    ):
        result, _ = run(rule, ids)
    assert result["added"] == 1, result
    update.assert_called_once()
    kwargs = update.call_args.kwargs
    assert kwargs["trace_id"] == ids[0]
    assert [str(p) for p in kwargs["project_ids"]] == [str(world.project.pk)]
    assert kwargs["tags"] == ["existing", "slow", "needs-review"]
    assert AutomationRuleReceipt.objects.filter(rule=rule).count() == 1
    with patch("tracer.services.trace_tags.update_collector_trace_tags") as again:
        result, _ = run(rule, ids)
    assert again.call_count == 0 and result["added"] == 0


def test_add_tags_updates_postgres_trace_through_model(world):
    from tracer.models.trace import Trace

    trace = Trace.objects.create(
        project=world.project, name="pg trace", tags=[{"name": "kept", "color": "#fff"}]
    )
    rule = make_tags_rule(world, tags=("kept", "new"))
    with patch("tracer.services.trace_tags.update_collector_trace_tags") as update:
        result, _ = run(rule, [str(trace.pk)])
    assert result["added"] == 1
    assert update.call_count == 0
    trace.refresh_from_db()
    assert trace.tags == [{"name": "kept", "color": "#fff"}, "new"]


def test_add_tags_missing_trace_is_not_receipted(world):
    from tracer.services.trace_tags import TraceTagsNotFound

    rule = make_tags_rule(world)
    with (
        patch(
            "tracer.services.trace_tags.read_collector_trace_tags", return_value=None
        ),
        patch(
            "tracer.services.trace_tags.update_collector_trace_tags",
            side_effect=TraceTagsNotFound,
        ),
    ):
        result, _ = run(rule, [str(uuid.uuid4())])
    assert result["added"] == 0 and result["failed"] == 1
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()


def test_dry_run_never_delivers_or_tags(world):
    rule = make_webhook_rule(world)
    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            return_value=SimpleNamespace(ids=["a"], total_matching=1),
        ),
        patch(
            "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(f"{ACTIONS}.post_webhook") as post,
    ):
        result = evaluate_rule(rule, dry_run=True, user=world.user)
    assert post.call_count == 0
    assert result["matched"] == 1 and result["added"] == 0


def test_scheduler_runs_project_action_rules(world):
    from model_hub.tasks.annotation_automation import run_due_automation_rules

    rule = make_tags_rule(world)
    AutomationRule.no_workspace_objects.filter(pk=rule.pk).update(
        trigger_frequency="hourly"
    )
    with (
        patch(
            "model_hub.tasks.annotation_automation.automation_rule_entitlement_check",
            return_value=None,
        ),
        patch(
            "model_hub.tasks.annotation_automation.evaluate_rule",
            return_value={"matched": 0, "added": 0, "duplicates": 0},
        ) as evaluate,
    ):
        run_due_automation_rules()
    assert [call.args[0].pk for call in evaluate.call_args_list] == [rule.pk]


# ------------------------------------------------------- review regressions


@pytest.mark.django_db(transaction=True)
def test_delivered_receipts_survive_a_later_failure(world):
    rule = make_webhook_rule(world)
    ids = [str(uuid.uuid4())]
    with (
        patch(f"{ACTIONS}.post_webhook"),
        patch(
            "model_hub.utils.annotation_queue_helpers._update_rule_stats",
            side_effect=RuntimeError("db down"),
        ),
        pytest.raises(RuntimeError),
    ):
        run(rule, ids)
    # The webhook already left; its receipt must not roll back with the error.
    assert AutomationRuleReceipt.objects.filter(rule=rule).count() == 1


def test_switching_action_clears_dataset_binding_and_receipts(world):
    from model_hub.models.develop_dataset import Column, Dataset

    dataset = Dataset.no_workspace_objects.create(
        name="D", organization=world.organization, workspace=world.workspace
    )
    column = Column.no_workspace_objects.create(
        name="input", dataset=dataset, data_type="text", source="OTHERS"
    )
    rule = AutomationRule.no_workspace_objects.create(
        name="Dataset rule",
        destination="dataset",
        dataset=dataset,
        column_span_mapping=[{"column_id": str(column.pk), "span_field": "input"}],
        source_type="trace",
        project=world.project,
        organization=world.organization,
        created_by=world.user,
        conditions=world.scope,
    )
    AutomationRuleReceipt.objects.create(
        rule=rule,
        source_type="trace",
        source_scope=str(world.project.pk),
        source_id="t1",
    )
    response = api(
        world,
        "patch",
        {
            "destination": "webhook",
            "webhook_url": URL,
            "webhook_secret": SECRET,
        },
        pk=rule.pk,
    )
    assert response.status_code == 200, response.data
    rule.refresh_from_db()
    assert rule.destination == "webhook"
    assert rule.dataset_id is None and rule.column_span_mapping == []
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
