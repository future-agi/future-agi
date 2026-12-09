from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from sdk.views.evaluations import StandaloneEvalView

pytest_plugins = ["evaluations.tests.usage_step_support"]
pytestmark = [pytest.mark.requires_ee, pytest.mark.usefixtures("billing_config")]

CHECK_ID = "01234567-89ab-4def-8123-456789abcdef"
OTHER_CHECK_ID = "01234567-89ab-4def-8123-456789abcdee"


@pytest.fixture
def post_protect():
    factory = APIRequestFactory()
    view = StandaloneEvalView.as_view()
    result = SimpleNamespace(
        data={}, reason="ok", runtime=0.01, metadata={}, output_type="score", value=1.0
    )

    def get_template(*, eval_id):
        return SimpleNamespace(id=f"template-{eval_id}", name="tone", config={})

    with (
        patch("sdk.views.evaluations.get_mixpanel_properties", return_value={}),
        patch("sdk.views.evaluations.track_mixpanel_event"),
        patch("sdk.utils.evaluations._refuse_paused_custom_code"),
        patch(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            return_value=None,
        ),
        patch("sdk.utils.evaluations.EvalTemplate") as templates,
        patch("evaluations.engine.run_eval", return_value=result),
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            return_value={"total_cost": 0.001},
        ),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        templates.no_workspace_objects.get.side_effect = get_template

        def post(
            *,
            check_id=CHECK_ID,
            org_id="org-1",
            workspace_id="workspace-1",
            user_id=1,
            eval_id="101",
            text="Hello there.",
            max_tokens=10,
            config=None,
        ):
            headers = {"HTTP_X_GUARDRAIL_CHECK_ID": check_id} if check_id else {}
            request = factory.post(
                "/sdk/api/v1/eval/",
                {
                    "inputs": [{"input": text, "max_tokens": max_tokens}],
                    "config": {eval_id: config if config is not None else {}},
                    "protect_flash": True,
                },
                format="json",
                **headers,
            )
            request.workspace = SimpleNamespace(id=workspace_id)
            force_authenticate(
                request,
                user=SimpleNamespace(
                    id=user_id,
                    is_authenticated=True,
                    organization=SimpleNamespace(id=org_id),
                ),
            )
            emit.reset_mock()
            response = view(request)
            assert response.status_code == 200, response.data
            emit.assert_called_once()
            return (
                emit.call_args.args[0].event_id,
                response.data["result"][0]["evaluations"][0]["eval_id"],
            )

        yield post


def test_protect_http_retry_reuses_the_event_id_but_not_the_response_id(post_protect):
    first_event_id, first_response_id = post_protect(config={"a": 1, "b": 2})
    retry_event_id, retry_response_id = post_protect(config={"b": 2, "a": 1})

    assert first_event_id
    assert retry_event_id == first_event_id
    assert retry_response_id != first_response_id


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"check_id": OTHER_CHECK_ID}, id="check-id"),
        pytest.param({"org_id": "org-2"}, id="organization"),
        pytest.param({"user_id": 2}, id="user"),
        pytest.param({"eval_id": "102"}, id="template"),
        pytest.param({"text": "Goodbye."}, id="input"),
        pytest.param({"max_tokens": 20}, id="token-limit"),
        pytest.param({"config": {"threshold": 2}}, id="config"),
    ],
)
def test_distinct_protect_operations_have_distinct_event_ids(post_protect, change):
    first_event_id, _ = post_protect()
    other_event_id, _ = post_protect(**change)

    assert other_event_id != first_event_id


def test_resolved_workspace_does_not_change_the_retry_event_id(post_protect):
    first_event_id, _ = post_protect()
    retry_event_id, _ = post_protect(workspace_id="workspace-2")

    assert retry_event_id == first_event_id


@pytest.mark.parametrize(
    "header",
    [
        None,
        "not-a-uuid",
        CHECK_ID.upper(),
        CHECK_ID.replace("-", ""),
        f"{{{CHECK_ID}}}",
    ],
)
def test_protect_without_a_canonical_check_id_uses_fresh_event_ids(
    post_protect, header
):
    first_event_id, _ = post_protect(check_id=header)
    second_event_id, _ = post_protect(check_id=header)

    assert second_event_id != first_event_id
