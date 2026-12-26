"""Tests for composite SDK eval validation/execution and async idempotency hooks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.types import CompositeChildResult
from model_hub.utils.composite_execution import CompositeRunOutcome
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer
from sdk.utils.async_evaluations import _handle_async_eval
from sdk.utils.evaluations import StandaloneEvalRequestError, _run_eval


class _LinkQuerySet(list):
    def select_related(self, *args):
        return self

    def order_by(self, *args):
        return self


def _request_ctx(org, ws, template):
    req = SimpleNamespace(organization=org, workspace=ws)
    return {"request": req, "eval_template": template}


def test_composite_serializer_accepts_union_of_child_keys_and_rejects_extras():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    child_a = SimpleNamespace(
        id=uuid4(),
        name="child-a-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["input", "output"],
            "code": "def evaluate(input, output):\n    return {'score': 1.0}\n",
        },
    )
    child_b = SimpleNamespace(
        id=uuid4(),
        name="child-b-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["expected"],
            "optional_keys": ["context"],
            "code": "def evaluate(expected, context=''):\n    return {'score': 1.0}\n",
        },
    )
    parent = SimpleNamespace(
        id=uuid4(),
        name="composite-parent-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={"output": "score"},
    )
    links = _LinkQuerySet(
        [
            SimpleNamespace(child=child_a, child_id=child_a.id, order=0),
            SimpleNamespace(child=child_b, child_id=child_b.id, order=1),
        ]
    )

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=links,
    ):
        ok = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {
                    "input": "hello",
                    "output": "world",
                    "expected": "world",
                    "context": "ctx",
                },
            },
            context=_request_ctx(org, ws, parent),
        )
        assert ok.is_valid(), ok.errors

        bad = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"bogus_key": "x"},
            },
            context=_request_ctx(org, ws, parent),
        )
        assert not bad.is_valid()
        msg = str(bad.errors["inputs"])
        assert "bogus_key" in msg
        assert "input" in msg
        assert "expected" in msg


def test_composite_serializer_accepts_any_keys_for_kwargs_code_child():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    kwargs_child = SimpleNamespace(
        id=uuid4(),
        name="kwargs-child-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "code": "def evaluate(**kwargs):\n    return {'score': 1.0}\n",
        },
    )
    parent = SimpleNamespace(
        id=uuid4(),
        name="composite-kwargs-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={"output": "score"},
    )
    links = _LinkQuerySet(
        [SimpleNamespace(child=kwargs_child, child_id=kwargs_child.id, order=0)]
    )

    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=links,
    ):
        ser = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": parent.name,
                "inputs": {"dynamic_field": "abc", "another_key": "xyz"},
            },
            context=_request_ctx(org, ws, parent),
        )
        assert ser.is_valid(), ser.errors


def test_composite_serializer_rejects_empty_composite():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    empty_parent = SimpleNamespace(
        id=uuid4(),
        name="composite-empty-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={},
    )
    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_LinkQuerySet([]),
    ):
        ser = ConfigureEvaluationsSerializer(
            data={"eval_templates": empty_parent.name, "inputs": {}},
            context=_request_ctx(org, ws, empty_parent),
        )
        assert not ser.is_valid()
        assert "no children" in str(ser.errors["inputs"]).lower()


def test_run_eval_executes_composite_template_without_eval_type_id():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    child = SimpleNamespace(
        id=uuid4(),
        name="child-exec-sdk",
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
            "code": "def evaluate(output):\n    return {'score': 0.9}\n",
        },
    )
    parent = SimpleNamespace(
        id=uuid4(),
        name="composite-exec-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        config={},
    )
    links = _LinkQuerySet(
        [SimpleNamespace(child=child, child_id=child.id, pinned_version=None, order=0)]
    )

    fake_outcome = CompositeRunOutcome(
        child_results=[
            CompositeChildResult(
                child_id=str(child.id),
                child_name=child.name,
                order=0,
                status="completed",
                score=0.9,
                output=0.9,
                reason="looks good",
            )
        ],
        aggregate_score=0.9,
        aggregate_pass=True,
        summary="1/1 passed",
        error_localizer_results=None,
    )
    with (
        patch(
            "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
            return_value=links,
        ),
        patch(
            "model_hub.utils.composite_execution.prepare_composite_child",
            return_value=(child, None),
        ),
        patch(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            return_value=fake_outcome,
        ) as mock_exec,
    ):
        result = _run_eval(
            parent,
            {"output": "hello"},
            None,
            user,
            ws,
            organization=org,
        )

    mock_exec.assert_called_once()
    assert result["value"] == pytest.approx(0.9)
    assert result["failure"] is False
    assert result["data"]["aggregate_score"] == pytest.approx(0.9)
    assert len(result["data"]["children"]) == 1


def test_run_eval_empty_composite_raises_400_request_error():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    empty_parent = SimpleNamespace(
        id=uuid4(),
        name="composite-empty-run-sdk",
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={},
    )
    with patch(
        "model_hub.models.evals_metric.CompositeEvalChild.objects.filter",
        return_value=_LinkQuerySet([]),
    ):
        with pytest.raises(StandaloneEvalRequestError) as exc_info:
            _run_eval(
                empty_parent,
                {},
                None,
                user,
                ws,
                organization=org,
            )
    assert exc_info.value.status_code == 400


def test_async_eval_threads_on_evaluation_created_callback():
    org = SimpleNamespace(id=uuid4())
    ws = SimpleNamespace(id=uuid4())
    user = SimpleNamespace(id=uuid4(), organization=org)
    template = SimpleNamespace(
        id=uuid4(),
        name="async-callback-template",
        owner=OwnerChoices.USER.value,
        config={"eval_type_id": "CustomCodeEval", "required_keys": ["output"]},
    )
    eval_row = SimpleNamespace(id=uuid4())
    created_records = []
    start_workflow = MagicMock()

    with (
        patch(
            "sdk.utils.async_evaluations.get_current_organization",
            return_value=org,
        ),
        patch(
            "sdk.utils.async_evaluations.Evaluation.objects.create",
            return_value=eval_row,
        ),
        patch(
            "tfc.temporal.evaluations.start_evaluation_workflow",
            side_effect=start_workflow,
        ),
        # No database here: run the start deferred to commit right away, as
        # Django does outside a transaction.
        patch(
            "sdk.utils.async_evaluations.transaction.on_commit",
            side_effect=lambda callback: callback(),
        ),
    ):
        results = _handle_async_eval(
            eval_template=template,
            inputs={"output": "hello"},
            model=None,
            user=user,
            workspace=ws,
            is_batched=False,
            span_id=None,
            custom_eval_name=None,
            trace_eval=False,
            on_evaluation_created=lambda ev: created_records.append(ev.id),
        )

    items = results[0]["evaluations"]
    assert len(items) == 1
    assert created_records == [eval_row.id]
    assert str(items[0]["eval_id"]) == str(eval_row.id)
    start_workflow.assert_called_once_with(evaluation_id=str(eval_row.id))


@pytest.mark.django_db
def test_new_eval_api_composite_sync_and_poll_return_structured_children(
    api_client, user, organization, workspace
):
    """Unmocked API test: POST /sdk/api/v1/new-eval/ on a real DB composite eval
    (with deterministic function children) returns aggregate score and
    data.children in both sync response and async poll."""
    from accounts.models.user import OrgApiKey
    from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
    from model_hub.models.evaluation import Evaluation, StatusChoices
    from sdk.utils.evaluations import _run_eval

    child_a = EvalTemplate.objects.create(
        name=f"comp-child-lev-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "LevenshteinSimilarity",
            "function_eval": True,
            "required_keys": ["output", "expected"],
            "output": "score",
        },
    )
    child_b = EvalTemplate.objects.create(
        name=f"comp-child-contains-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "Contains",
            "function_eval": True,
            "required_keys": ["output"],
            "params": {"keyword": "hello"},
            "output": "Pass/Fail",
        },
    )
    parent = EvalTemplate.objects.create(
        name=f"comp-parent-api-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={"output": "score"},
    )
    CompositeEvalChild.objects.create(parent=parent, child=child_a, weight=1.0, order=0)
    CompositeEvalChild.objects.create(parent=parent, child=child_b, weight=1.0, order=1)

    api_key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )

    # 1. Sync POST /sdk/api/v1/new-eval/
    sync_resp = api_client.post(
        "/sdk/api/v1/new-eval/",
        {
            "eval_name": parent.name,
            "inputs": {"output": "hello world", "expected": "hello world"},
            "is_async": False,
        },
        format="json",
    )
    assert sync_resp.status_code == 200, sync_resp.content
    sync_body = sync_resp.json()
    eval_entry = sync_body["result"][0]["evaluations"][0]
    assert eval_entry["name"] == parent.name
    assert "data" in eval_entry
    assert isinstance(eval_entry["data"].get("children"), list)
    assert len(eval_entry["data"]["children"]) == 2

    # 2. Poll GET /sdk/api/v1/new-eval/?eval_id=<id> returns data.children too.
    eval_id = eval_entry["eval_id"]
    assert eval_id is not None
    poll_resp = api_client.get(
        "/sdk/api/v1/new-eval/",
        {"eval_id": str(eval_id)},
    )
    assert poll_resp.status_code == 200, poll_resp.content
    poll_result = poll_resp.json()["result"]["result"]
    assert poll_result["name"] == parent.name
    assert "data" in poll_result
    assert isinstance(poll_result["data"].get("children"), list)
    assert len(poll_result["data"]["children"]) == 2

    # 3. Async path: _run_eval produces data.children and persists it on Evaluation.
    async_raw = _run_eval(
        eval_template=parent,
        inputs={"output": "hello world", "expected": "hello world"},
        model=None,
        user=user,
        workspace=workspace,
        eval_config={},
        organization=organization,
    )
    async_row = Evaluation.objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=parent,
        input_data={"output": "hello world", "expected": "hello world"},
        data=async_raw.get("data"),
        reason=async_raw.get("reason"),
        runtime=async_raw.get("runtime", 0),
        output_type=async_raw.get("output"),
        value=async_raw.get("value"),
        status=StatusChoices.COMPLETED,
    )
    async_poll = api_client.get(
        "/sdk/api/v1/new-eval/",
        {"eval_id": str(async_row.id)},
    )
    assert async_poll.status_code == 200, async_poll.content
    async_poll_result = async_poll.json()["result"]["result"]
    assert len(async_poll_result["data"]["children"]) == 2


@pytest.mark.django_db
def test_composite_eval_idempotency_replay_conflict_and_api_call_logs(
    api_client, user, organization, workspace
):
    """OME-1824 AC3 & AC4:
    - Composite POST /sdk/api/v1/new-eval/ with Idempotency-Key executes once,
      records APICallLog rows for children + zero-cost parent, replays the exact
      response without duplicate Evaluation or APICallLog rows on retry, and
      returns 409 idempotency_key_reused when the same key is reused with a
      different body."""
    from accounts.models.user import OrgApiKey
    from ee.usage.models.usage import APICallLog
    from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
    from model_hub.models.evaluation import Evaluation

    child_a = EvalTemplate.objects.create(
        name=f"comp-idem-a-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "LevenshteinSimilarity",
            "function_eval": True,
            "required_keys": ["output", "expected"],
            "output": "score",
        },
    )
    child_b = EvalTemplate.objects.create(
        name=f"comp-idem-b-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "LevenshteinSimilarity",
            "function_eval": True,
            "required_keys": ["output", "expected"],
            "output": "score",
        },
    )
    parent = EvalTemplate.objects.create(
        name=f"comp-idem-parent-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={"output": "score"},
    )
    CompositeEvalChild.objects.create(parent=parent, child=child_a, weight=1.0, order=0)
    CompositeEvalChild.objects.create(parent=parent, child=child_b, weight=1.0, order=1)

    api_key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )

    idem_key = f"comp-idem-{uuid4().hex}"
    body = {
        "eval_name": parent.name,
        "inputs": {"output": "hello world", "expected": "hello world"},
        "is_async": False,
    }

    # 1) First POST runs parent + 2 children and creates APICallLog parent + child rows
    first = api_client.post(
        "/sdk/api/v1/new-eval/",
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem_key,
    )
    assert first.status_code == 200, first.content
    first_json = first.json()
    first_entry = first_json["result"][0]["evaluations"][0]
    assert len(first_entry["data"]["children"]) == 2

    eval_count_after_first = Evaluation.objects.filter(
        organization=organization, eval_template=parent
    ).count()
    assert eval_count_after_first == 1

    logs_after_first = list(
        APICallLog.objects.filter(organization=organization).values(
            "source_id", "cost", "deducted_cost"
        )
    )
    source_ids = {str(row["source_id"]) for row in logs_after_first}
    assert str(parent.id) in source_ids
    assert str(child_a.id) in source_ids
    assert str(child_b.id) in source_ids
    parent_logs = [r for r in logs_after_first if str(r["source_id"]) == str(parent.id)]
    assert len(parent_logs) == 1
    assert float(parent_logs[0]["cost"] or 0) == 0.0
    assert float(parent_logs[0]["deducted_cost"] or 0) == 0.0
    log_count_after_first = len(logs_after_first)

    # 2) Replay with same Idempotency-Key & same body returns identical response without re-running or duplicating logs
    replay = api_client.post(
        "/sdk/api/v1/new-eval/",
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem_key,
    )
    assert replay.status_code == 200, replay.content
    assert replay.json() == first_json
    assert (
        Evaluation.objects.filter(
            organization=organization, eval_template=parent
        ).count()
        == eval_count_after_first
    )
    assert (
        APICallLog.objects.filter(organization=organization).count()
        == log_count_after_first
    )

    # 3) Same Idempotency-Key with different payload -> 409 idempotency_key_reused
    conflict = api_client.post(
        "/sdk/api/v1/new-eval/",
        {
            "eval_name": parent.name,
            "inputs": {"output": "different payload", "expected": "different"},
            "is_async": False,
        },
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem_key,
    )
    assert conflict.status_code == 409, conflict.content
    assert conflict.json().get("code") == "idempotency_key_reused"
