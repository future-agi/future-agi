import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from agentcc.models.api_key import AgentccAPIKey
from rest_framework.test import APIRequestFactory
from tfc.envelope_nonces import MemoryNonceStore
from tfc.service_envelope import sign_request

from accounts.models import Workspace
from sdk.views.evaluations import StandaloneEvalView

pytest_plugins = ["evaluations.tests.usage_step_support"]
pytestmark = [pytest.mark.requires_ee, pytest.mark.usefixtures("billing_config")]


def test_unpinned_gateway_retry_keeps_its_event_id_after_workspace_switch(
    user, workspace
):
    next_workspace = Workspace.objects.create(
        name="Other test workspace", organization=user.organization, created_by=user
    )
    gateway_key = AgentccAPIKey.no_workspace_objects.create(
        organization=user.organization,
        user=user,
        name="Test gateway credential",
        gateway_key_id="test_protect_gateway",
        key_hash="a" * 64,
        status=AgentccAPIKey.ACTIVE,
    )
    keys = {("gateway", "fa-eval", "k1"): b"test-only-protect-envelope-pair-000000"}
    body = b'{"inputs":[{"input":"Hello there."}],"config":{"101":{}},"protect_flash":true}'
    route = "/sdk/api/v1/eval/"
    factory = APIRequestFactory()
    view = StandaloneEvalView.as_view()

    def post_at(preferred_workspace):
        type(user)._base_manager.filter(pk=user.pk).update(
            config={
                "orgWorkspaceMap": {
                    str(user.organization_id): str(preferred_workspace.pk)
                }
            }
        )
        envelope = sign_request(
            keys=keys,
            issuer="gateway",
            audience="fa-eval",
            method="POST",
            route=route,
            body=body,
            org=user.organization_id,
            user=user.pk,
            workspace="-",
            via=f"key:{gateway_key.gateway_key_id}",
            scope="eval",
        )
        return view(
            factory.generic(
                "POST",
                route,
                body,
                content_type="application/json",
                HTTP_X_FA_ENVELOPE=envelope,
                HTTP_X_GUARDRAIL_CHECK_ID="01234567-89ab-4def-8123-456789abcdef",
            )
        )

    template = SimpleNamespace(id="template-101", name="tone", config={})
    result = SimpleNamespace(
        data={}, reason="ok", runtime=0.01, metadata={}, output_type="score", value=1.0
    )
    with (
        patch("accounts.services.eval_envelope.pair_keys", return_value=keys),
        patch(
            "accounts.services.eval_envelope.DurableNonceStore",
            return_value=MemoryNonceStore(epoch=time.time() - 60),
        ),
        patch("accounts.services.eval_envelope.credential_is_revoked", return_value=False),
        patch("sdk.views.evaluations.get_mixpanel_properties", return_value={}),
        patch("sdk.views.evaluations.track_mixpanel_event"),
        patch("sdk.utils.evaluations._refuse_paused_custom_code"),
        patch(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            return_value=None,
        ),
        patch("sdk.utils.evaluations.EvalTemplate") as templates,
        patch("evaluations.engine.run_eval", return_value=result) as run_eval,
        patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            return_value={"total_cost": 0.001},
        ),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        templates.no_workspace_objects.get.return_value = template
        with patch.object(
            StandaloneEvalView._gm,
            "success_response",
            side_effect=RuntimeError("Response construction failed after evaluation"),
        ):
            first = post_at(workspace)
        assert first.status_code == 500, first.data
        emit.assert_called_once()

        retry = post_at(next_workspace)
        assert retry.status_code == 200, retry.data

    assert [call.args[0].workspace_id for call in run_eval.call_args_list] == [
        str(workspace.pk),
        str(next_workspace.pk),
    ]
    first_event_id, retry_event_id = [
        call.args[0].event_id for call in emit.call_args_list
    ]
    assert first_event_id
    assert retry_event_id == first_event_id
