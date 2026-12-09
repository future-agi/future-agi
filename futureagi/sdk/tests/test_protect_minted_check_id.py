from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models import OrgApiKey, Workspace
from evaluations.usage_step import step_event_id
from model_hub.models.evals_metric import EvalTemplate
from sdk.utils import evaluations as sdk_evaluations
from sdk.views.evaluations import StandaloneEvalView
from tfc.constants.api_calls import APICallStatusChoices

pytest_plugins = ["evaluations.tests.usage_step_support"]
pytestmark = [pytest.mark.requires_ee, pytest.mark.usefixtures("billing_config")]

CHECK_HINT = "a1234567-89ab-4def-8123-456789abcdef"


@pytest.fixture
def protect_endpoint(user, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name="protect_receipt_test",
        eval_id=991470,
        config={"required_keys": ["input", "response"]},
    )
    pairs = {}
    for label in ("first", "second"):
        public_id = f"test_protect_pair_{label}"
        secret = f"test_protect_secret_{label}"
        OrgApiKey.objects.create(
            organization=user.organization,
            user=user,
            api_key=public_id,
            secret_key=secret,
            name=f"Protect test key {label}",
            enabled=True,
            type="user",
        )
        pairs[label] = {"HTTP_X_API_KEY": public_id, "HTTP_X_SECRET_KEY": secret}

    client = APIClient()
    result = SimpleNamespace(
        data={}, reason="ok", runtime=0.01, metadata={}, output_type="score", value=1.0
    )

    with (
        patch("analytics.utils.mixpanel_tracker.track_event"),
        patch("ee.usage.services.metering.check_usage", return_value=Mock(allowed=True)),
        patch(
            "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
            side_effect=lambda **_: Mock(
                status=APICallStatusChoices.PROCESSING.value, config="{}"
            ),
        ),
        patch("evaluations.engine.run_eval", return_value=result) as run_eval,
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            return_value={"total_cost": 0.001},
        ),
        patch("ee.usage.services.emitter.emit") as publish,
    ):

        def post(
            *,
            hint=CHECK_HINT,
            pair="first",
            access_token=None,
            text="Check this text.",
            overrides=None,
            workspace_header=None,
            workspace_query=None,
            expected_status=200,
        ):
            headers = (
                {"HTTP_AUTHORIZATION": f"Bearer {access_token}"}
                if access_token is not None
                else pairs[pair].copy()
            )
            if hint is not None:
                headers["HTTP_X_GUARDRAIL_CHECK_ID"] = hint
            path = "/sdk/api/v1/eval/"
            if workspace_header is not None:
                headers["HTTP_X_WORKSPACE_ID"] = str(workspace_header)
            if workspace_query is not None:
                path += f"?workspace_id={workspace_query}"
            response = client.post(
                path,
                {
                    "inputs": [{"input": text}],
                    "config": {str(template.eval_id): overrides or {}},
                    "protect_flash": True,
                },
                format="json",
                **headers,
            )
            assert response.status_code == expected_status, response.data
            if expected_status == 200:
                return response.data["result"][0]["evaluations"][0]

        def requests():
            return [call.args[0] for call in run_eval.call_args_list]

        def distinct_receipts(*, sends):
            ids = [call.args[0].event_id for call in publish.call_args_list]
            assert len(ids) == sends
            assert all(ids)
            return len(set(ids))

        yield SimpleNamespace(
            post=post,
            template=template,
            requests=requests,
            publish=publish,
            distinct_receipts=distinct_receipts,
        )


@pytest.mark.parametrize(
    "template_config",
    [
        pytest.param({"required_keys": ["input", "context"]}, id="modified-template"),
        pytest.param(
            {"required_keys": ["input", "response"], "output": "Pass/Fail"},
            id="modified-config-only",
        ),
    ],
)
def test_separate_requests_preserve_distinct_receipts(protect_endpoint, template_config):
    endpoint = protect_endpoint
    endpoint.post()
    EvalTemplate.no_workspace_objects.filter(pk=endpoint.template.pk).update(
        config=template_config
    )
    endpoint.post()

    first, second = endpoint.requests()
    assert first.eval_template.pk == second.eval_template.pk
    assert second.eval_template.config == template_config != first.eval_template.config
    distinct_evaluations = first.inputs != second.inputs
    assert distinct_evaluations == ("context" in template_config["required_keys"])
    distinct = endpoint.distinct_receipts(sends=2)
    assert distinct == 2, f"{distinct_evaluations=}, sends=2, {distinct=}"


def test_reused_hint_with_different_content_has_distinct_receipts(protect_endpoint):
    protect_endpoint.post()
    protect_endpoint.post(text="Check a different text.")

    assert protect_endpoint.distinct_receipts(sends=2) == 2


def test_reused_hint_by_different_api_keys_has_distinct_receipts(protect_endpoint):
    protect_endpoint.post(pair="first")
    protect_endpoint.post(pair="second")

    assert protect_endpoint.distinct_receipts(sends=2) == 2


def test_same_principal_hint_and_content_reuse_one_receipt(protect_endpoint):
    protect_endpoint.post(overrides={"a": 1, "b": 2})
    protect_endpoint.post(overrides={"b": 2, "a": 1})

    assert protect_endpoint.distinct_receipts(sends=2) == 1


@pytest.mark.parametrize("selector", ["workspace_header", "workspace_query"])
def test_pair_auth_explicit_workspaces_use_distinct_receipts(
    protect_endpoint, user, workspace, selector
):
    endpoint = protect_endpoint
    other_workspace = Workspace.objects.create(
        name="Explicit Protect workspace",
        organization=user.organization,
        created_by=user,
    )

    endpoint.post(**{selector: workspace.pk})
    endpoint.post(**{selector: other_workspace.pk})
    # The header takes precedence and names the same workspace as the first check.
    endpoint.post(workspace_header=workspace.pk, workspace_query=other_workspace.pk)

    assert [request.workspace_id for request in endpoint.requests()] == [
        str(workspace.pk),
        str(other_workspace.pk),
        str(workspace.pk),
    ]
    first, second, retry = [
        call.args[0].event_id for call in endpoint.publish.call_args_list
    ]
    assert first and second
    assert first == retry
    assert first != second


def test_jwt_receipts_follow_the_resolved_workspace(protect_endpoint, user, workspace):
    endpoint = protect_endpoint
    other_workspace = Workspace.objects.create(
        name="Other JWT Protect workspace",
        organization=user.organization,
        created_by=user,
    )
    login = APIClient().post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == 200
    access_token = login.data["access"]

    endpoint.post(access_token=access_token, workspace_header=workspace.pk)
    endpoint.post(access_token=access_token, workspace_header=other_workspace.pk)
    endpoint.post(access_token=access_token, workspace_query=workspace.pk)

    assert [request.workspace_id for request in endpoint.requests()] == [
        str(workspace.pk),
        str(other_workspace.pk),
        str(workspace.pk),
    ]
    first, second, retry = [
        call.args[0].event_id for call in endpoint.publish.call_args_list
    ]
    assert first and second
    assert first == retry
    distinct = len({first, second})
    assert distinct == 2, "two resolved JWT workspaces must have distinct receipt IDs"


def test_pair_auth_retry_after_publish_and_workspace_switch_reuses_receipt(
    protect_endpoint, user, workspace
):
    endpoint = protect_endpoint
    next_workspace = Workspace.objects.create(
        name="Other Protect test workspace",
        organization=user.organization,
        created_by=user,
    )

    with patch.object(
        StandaloneEvalView._gm,
        "success_response",
        side_effect=RuntimeError("Response construction failed after evaluation"),
    ):
        endpoint.post(expected_status=500)
    assert endpoint.distinct_receipts(sends=1) == 1

    type(user)._base_manager.filter(pk=user.pk).update(
        config={
            **(user.config or {}),
            "orgWorkspaceMap": {str(user.organization_id): str(next_workspace.pk)},
        }
    )
    endpoint.post()

    first, retry = endpoint.requests()
    assert [first.workspace_id, retry.workspace_id] == [
        str(workspace.pk),
        str(next_workspace.pk),
    ]
    assert first.inputs == retry.inputs
    assert first.eval_template.pk == retry.eval_template.pk
    distinct = endpoint.distinct_receipts(sends=2)
    assert distinct == 1, f"sends=2, {distinct=}"


def test_checks_without_hint_each_have_a_receipt(protect_endpoint):
    protect_endpoint.post(hint=None)
    protect_endpoint.post(hint=None)

    assert protect_endpoint.distinct_receipts(sends=2) == 2


@pytest.mark.parametrize("stage", ["digest", "event-hmac"])
def test_mint_error_keeps_checks_successful_with_fresh_receipts(protect_endpoint, stage):
    endpoint = protect_endpoint
    hmac = sdk_evaluations._protect_hmac

    def sign(key, purpose, *fields):
        if purpose == "event":
            raise RuntimeError("test event signing failure")
        return hmac(key, purpose, *fields)

    injection = (
        patch.object(
            sdk_evaluations,
            "_protect_payload_digest",
            side_effect=RuntimeError("test digest failure"),
        )
        if stage == "digest"
        else patch.object(sdk_evaluations, "_protect_hmac", side_effect=sign)
    )
    with injection, capture_logs() as logs:
        checks = [endpoint.post(), endpoint.post()]

    assert len(endpoint.requests()) == 2
    assert endpoint.distinct_receipts(sends=2) == 2
    for check, call in zip(checks, endpoint.publish.call_args_list, strict=True):
        assert check["output"] == 1.0
        assert call.args[0].event_id == step_event_id(
            {
                "evaluated": check["eval_id"],
                "run": check["eval_id"],
                "evaluator": endpoint.template.pk,
            }
        )
    refusals = [entry for entry in logs if entry.get("reason") == "hint_mint_failed"]
    assert len(refusals) == 2
    assert all(set(entry) == {"event", "reason", "log_level"} for entry in refusals)


@pytest.mark.parametrize("accept_retry", [True, False], ids=["recovered", "exhausted"])
def test_publish_retries_the_same_receipt_without_changing_verdict(
    protect_endpoint, accept_retry
):
    endpoint = protect_endpoint
    accepted = []

    def emit(event):
        if endpoint.publish.call_count == 1 or not accept_retry:
            raise RuntimeError("test publish failure before acceptance")
        accepted.append(event)

    endpoint.publish.side_effect = emit
    with capture_logs() as logs:
        check = endpoint.post()

    assert check["output"] == 1.0
    assert len(endpoint.requests()) == 1
    assert endpoint.distinct_receipts(sends=2) == 1
    first, retry = [call.args[0] for call in endpoint.publish.call_args_list]
    assert first is retry
    if accept_retry:
        assert len(accepted) == 1
        assert accepted[0] is first
    else:
        assert accepted == []
    refusals = [entry for entry in logs if entry.get("reason") == "publish_failed"]
    assert len(refusals) == (0 if accept_retry else 1)
    assert all(set(entry) == {"event", "reason", "log_level"} for entry in refusals)


@pytest.mark.parametrize(
    ("hint", "reason"),
    [
        pytest.param(CHECK_HINT.upper(), "hint_malformed", id="malformed"),
        pytest.param(CHECK_HINT + "x", "hint_too_long", id="over-long"),
    ],
)
def test_ignored_hint_keeps_checks_independent(protect_endpoint, hint, reason):
    with capture_logs() as logs:
        protect_endpoint.post(hint=hint)
        protect_endpoint.post(hint=hint)

    assert protect_endpoint.distinct_receipts(sends=2) == 2
    refusals = [entry for entry in logs if entry.get("reason") == reason]
    assert len(refusals) == 2
    assert all(set(entry) == {"event", "reason", "log_level"} for entry in refusals)


def test_same_hint_is_reused_only_within_the_retry_window(protect_endpoint):
    with patch.object(cache, "add", wraps=cache.add) as add:
        protect_endpoint.post()
        protect_endpoint.post()

    assert protect_endpoint.distinct_receipts(sends=2) == 1
    retry_entries = [
        call for call in add.call_args_list if call.args[0].startswith("protect-hint:")
    ]
    assert len(retry_entries) == 2
    cache_key = retry_entries[0].args[0]
    assert CHECK_HINT not in cache_key
    assert all(
        call.args[0] == cache_key and call.kwargs["timeout"] == 900
        for call in retry_entries
    )
    cache.delete(cache_key)
    protect_endpoint.post()

    assert protect_endpoint.distinct_receipts(sends=3) == 2


@pytest.mark.parametrize("operation", ["add", "get"])
def test_unavailable_hint_cache_keeps_checks_independent(protect_endpoint, operation):
    cache_method = getattr(cache, operation)

    def cache_operation(key, *args, **kwargs):
        if key.startswith("protect-hint:"):
            raise RuntimeError("test cache failure")
        return cache_method(key, *args, **kwargs)

    with patch.object(cache, operation, side_effect=cache_operation), capture_logs() as logs:
        protect_endpoint.post()
        protect_endpoint.post()

    assert protect_endpoint.distinct_receipts(sends=2) == 2
    for reason in ("hint_cache_unavailable", "hint_mint_failed"):
        refusals = [entry for entry in logs if entry.get("reason") == reason]
        assert len(refusals) == 2
        assert all(set(entry) == {"event", "reason", "log_level"} for entry in refusals)
