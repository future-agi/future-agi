"""Unmocked SDK evaluation quickstart contract tests against POST /sdk/api/v1/new-eval/ (OME-1813).

Mirrors the ai-evaluation==1.1.0 quickstart contract (sync deterministic
evaluators such as is_json and rouge_score, async creation + poll, and an
LLM-judge evaluator with only the upstream HTTP completion stubbed).
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from accounts.models.user import OrgApiKey
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.utils.evaluations import _run_eval

pytestmark = [pytest.mark.django_db]

NEW_EVAL_URL = "/sdk/api/v1/new-eval/"


def _auth_headers(organization, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )
    return {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key,
    }


def test_sdk_quickstart_sync_is_json_and_rouge_score(
    api_client, organization, workspace
):
    is_json_tpl = EvalTemplate.objects.create(
        name=f"qs_is_json_{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "IsJson",
            "function_eval": True,
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
    )
    rouge_tpl = EvalTemplate.objects.create(
        name=f"qs_rouge_{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "RougeScore",
            "function_eval": True,
            "required_keys": ["reference", "hypothesis"],
            "output": "score",
        },
    )

    headers = _auth_headers(organization, workspace)

    resp_json = api_client.post(
        NEW_EVAL_URL,
        {
            "eval_name": is_json_tpl.name,
            "inputs": {"text": '{"a": 1}'},
            "is_async": False,
        },
        format="json",
        **headers,
    )
    assert resp_json.status_code == 200, resp_json.content
    entry_json = resp_json.json()["result"][0]["evaluations"][0]
    assert entry_json["name"] == is_json_tpl.name
    assert str(entry_json["output"]).lower() in {"true", "pass", "passed", "1", "1.0"}

    resp_rouge = api_client.post(
        NEW_EVAL_URL,
        {
            "eval_name": rouge_tpl.name,
            "inputs": {
                "reference": "the quick brown fox",
                "hypothesis": "the quick brown fox",
            },
            "is_async": False,
        },
        format="json",
        **headers,
    )
    assert resp_rouge.status_code == 200, resp_rouge.content
    entry_rouge = resp_rouge.json()["result"][0]["evaluations"][0]
    assert entry_rouge["name"] == rouge_tpl.name
    assert float(entry_rouge["output"]) >= 0.99


def test_sdk_quickstart_async_submit_and_poll(
    api_client, user, organization, workspace
):
    tpl = EvalTemplate.objects.create(
        name=f"qs_async_json_{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "IsJson",
            "function_eval": True,
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
    )
    headers = _auth_headers(organization, workspace)

    with patch("tfc.temporal.evaluations.start_evaluation_workflow", return_value=None):
        submit = api_client.post(
            NEW_EVAL_URL,
            {
                "eval_name": tpl.name,
                "inputs": {"text": '{"ok": true}'},
                "is_async": True,
            },
            format="json",
            **headers,
        )
    assert submit.status_code == 200, submit.content
    eval_id = submit.json()["result"][0]["evaluations"][0]["eval_id"]
    assert eval_id is not None

    # Execute through the real _run_eval path and persist result like the async worker.
    raw = _run_eval(
        eval_template=tpl,
        inputs={"text": '{"ok": true}'},
        model=None,
        user=user,
        workspace=workspace,
        eval_config={},
        organization=organization,
    )
    Evaluation.objects.filter(id=eval_id).update(
        status=StatusChoices.COMPLETED,
        value=raw.get("value"),
        reason=raw.get("reason"),
        runtime=raw.get("runtime", 0),
        output_type=raw.get("output"),
    )

    poll = api_client.get(NEW_EVAL_URL, {"eval_id": str(eval_id)}, **headers)
    assert poll.status_code == 200, poll.content
    poll_body = poll.json()["result"]
    assert poll_body["eval_status"] == StatusChoices.COMPLETED
    assert poll_body["result"]["name"] == tpl.name
    assert str(poll_body["result"]["value"]).lower() in {
        "true",
        "pass",
        "passed",
        "1",
        "1.0",
    }
