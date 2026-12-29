"""
SDK Evaluations API Tests

Tests for SDK evaluation endpoints that allow running evaluations via API.
Note: These endpoints use APIKeyAuthentication which accepts both JWT and API key auth.
"""

import builtins
import json
from unittest.mock import Mock, patch

import pytest
from rest_framework import status

MARKER = "MARKER-judge-text-7f3a"


@pytest.fixture
def api_key(organization, user, db):
    """Create an API key for testing SDK endpoints."""
    from accounts.models import OrgApiKey

    api_key, _ = OrgApiKey.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={
            "api_key": "test_api_key_12345",
            "secret_key": "test_secret_key_67890",
            "name": "Test API Key",
            "enabled": True,
            "type": "user",
        },
    )
    return api_key


@pytest.fixture
def sdk_client(api_client, api_key):
    """API client with SDK API key headers."""
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    return api_client


@pytest.fixture
def eval_template(user, db):
    """Create an eval template for testing.

    Requires user fixture to ensure organization and workspace exist for signals.
    """
    from model_hub.models.evals_metric import EvalTemplate

    template, _ = EvalTemplate.objects.get_or_create(
        name="Test Eval Template",
        defaults={
            "description": "A test evaluation template",
            "eval_id": 999002,  # Must be an integer
            "eval_tags": ["test"],
            "config": {
                "eval_type_id": "TestEval",
                "required_keys": ["input", "output"],
                "optional_keys": [],
            },
            "owner": "system",
            "organization": None,  # System template
        },
    )
    # This fixture is a global system template. The request-context signal
    # fills nullable organization/workspace fields on create, so reset them to
    # keep the row global, as the structure endpoint expects.
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=None,
        workspace=None,
    )
    template.refresh_from_db()
    return template


@pytest.fixture
def function_param_eval_template(user, db):
    """Create a function-eval template with function_params_schema."""
    from model_hub.models.evals_metric import EvalTemplate

    template, _ = EvalTemplate.objects.get_or_create(
        name="recall_at_k_sdk_test",
        defaults={
            "description": "Function params template for SDK tests",
            "eval_id": 999003,
            "eval_tags": ["FUNCTION", "RAG"],
            "config": {
                "eval_type_id": "RecallAtK",
                "required_keys": ["hypothesis", "reference"],
                "output": "score",
                "function_eval": True,
                "function_params_schema": {
                    "k": {
                        "type": "integer",
                        "default": None,
                        "nullable": True,
                        "minimum": 1,
                    }
                },
            },
            "owner": "system",
            "organization": None,
        },
    )
    return template


@pytest.fixture
def standalone_billing_unavailable(monkeypatch):
    """Exercise the real helper's optional-import fallback, not a fresh OSS boot.

    Root conftest supplies usage stubs in OSS runs, so reject the SDK helper's
    usage imports even when already loaded. Other application imports stay real;
    only the optional billing callable is set to its missing value.
    """
    from sdk.utils import evaluations

    original_import = builtins.__import__
    unavailable_imports = []

    def without_usage(name, globals=None, locals=None, fromlist=(), level=0):
        if (globals or {}).get("__name__") == evaluations.__name__ and (
            name == "ee.usage" or name.startswith("ee.usage.")
        ):
            unavailable_imports.append(name)
            raise ImportError("Optional usage package unavailable")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(builtins, "__import__", without_usage)
    return unavailable_imports


@pytest.fixture
def standalone_eval_result():
    from evaluations.engine import EvalResult

    return EvalResult(
        value=1.0,
        data={"input": "test input", "output": "test output"},
        reason="Evaluation completed",
        failure=None,
        runtime=0.1,
        model_used=None,
        metrics=[],
        metadata={"test": "success"},
        output_type="score",
    )


@pytest.mark.integration
class TestStandaloneEvalCostLogging:
    def test_engine_error_without_billing_preserves_original_exception(
        self, user, workspace, eval_template, standalone_billing_unavailable
    ):
        from sdk.utils import evaluations

        inputs = {"input": "test input", "output": "test output"}
        engine_error = RuntimeError("Evaluation engine failed")
        # Keep the real cost helper: absent billing legitimately returns None.
        log_row = evaluations._log_and_deduct_cost_for_standalone_eval(
            user, eval_template, False, inputs, workspace=workspace
        )
        assert log_row is None

        with patch("evaluations.engine.run_eval", side_effect=engine_error) as run:
            with pytest.raises(evaluations.StandaloneEvaluationError) as raised:
                evaluations._run_eval(eval_template, inputs, None, user, workspace)

        run.assert_called_once()
        assert str(raised.value) == str(engine_error)
        assert raised.value.args == (engine_error,)
        assert raised.value.__context__ is engine_error
        assert "ee.usage.services.metering" in standalone_billing_unavailable

    def test_engine_error_with_billing_updates_existing_log(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
    ):
        from model_hub.views.utils.evals import EVALUATION_FAILED_REASON
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        inputs = {"input": "test input", "output": "test output"}
        existing_config = {
            "input": inputs,
            "mappings": inputs,
            "source": "standalone_v2",
            "reference_id": str(user.id),
        }
        log_row = Mock(
            status=APICallStatusChoices.PROCESSING.value,
            config=json.dumps(existing_config),
        )
        bill = Mock(return_value=log_row)
        monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", bill)
        engine_error = RuntimeError("Evaluation engine failed")

        with patch("evaluations.engine.run_eval", side_effect=engine_error) as run:
            with pytest.raises(evaluations.StandaloneEvaluationError) as raised:
                evaluations._run_eval(eval_template, inputs, None, user, workspace)

        bill.assert_called_once()
        assert bill.call_args.kwargs["source_id"] == eval_template.id
        assert bill.call_args.kwargs["config"]["mappings"] == inputs
        run.assert_called_once()
        assert log_row.status == APICallStatusChoices.ERROR.value
        assert json.loads(log_row.config) == {
            **existing_config,
            "output": {"output": None, "reason": EVALUATION_FAILED_REASON},
        }
        log_row.save.assert_called_once_with()
        assert str(raised.value) == str(engine_error)
        assert raised.value.args == (engine_error,)
        assert raised.value.__context__ is engine_error

    def test_engine_error_text_is_neither_stored_nor_logged(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
    ):
        from structlog.testing import capture_logs

        from sdk.utils import evaluations

        inputs = {"input": "test input", "output": "test output"}
        log_row = Mock(status="processing", config=json.dumps({"mappings": inputs}))
        monkeypatch.setattr(
            evaluations,
            "log_and_deduct_cost_for_api_request",
            Mock(return_value=log_row),
        )
        engine_error = RuntimeError(f"provider replied 500: {MARKER}")

        with (
            capture_logs() as logs,
            patch("evaluations.engine.run_eval", side_effect=engine_error),
        ):
            with pytest.raises(evaluations.StandaloneEvaluationError):
                evaluations._run_eval(eval_template, inputs, None, user, workspace)

        assert MARKER not in log_row.config
        assert MARKER not in repr(logs)
        [failed] = [e for e in logs if e["event"] == "Standalone Eval | Failed"]
        assert failed["error_type"] == "RuntimeError"
        assert not [e for e in logs if e.get("exc_info")]

    def test_protect_engine_error_text_is_neither_stored_nor_logged(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
    ):
        from structlog.testing import capture_logs

        from sdk.utils import evaluations

        log_row = Mock(status="processing", config=json.dumps({}))
        monkeypatch.setattr(
            evaluations,
            "log_and_deduct_cost_for_api_request",
            Mock(return_value=log_row),
        )
        engine_error = RuntimeError(f"provider replied 500: {MARKER}")

        with (
            capture_logs() as logs,
            patch("evaluations.engine.run_eval", side_effect=engine_error),
        ):
            with pytest.raises(evaluations.StandaloneEvaluationError):
                evaluations._run_protect(
                    {"input": "test input"},
                    {},
                    False,
                    eval_template.eval_id,
                    user,
                    "sdk-uuid",
                    workspace=workspace,
                )

        assert MARKER not in log_row.config
        assert MARKER not in repr(logs)
        assert {e["event"] for e in logs} >= {"Protect Eval | Failed"}
        assert not [e for e in logs if e.get("exc_info")]

    @pytest.mark.requires_ee
    def test_input_too_large_to_grade_is_recorded_as_an_error_and_not_charged(
        self, user, workspace, eval_template, monkeypatch
    ):
        """The agent evaluator's refusal of an over-cap input costs nothing."""
        from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        inputs = {"input": "test input", "output": "test output"}
        log_row = Mock(
            status=APICallStatusChoices.PROCESSING.value,
            config=json.dumps({"mappings": inputs}),
            deducted_cost=0,
        )
        monkeypatch.setattr(
            evaluations,
            "log_and_deduct_cost_for_api_request",
            Mock(return_value=log_row),
        )
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *a, **kw: Mock(allowed=True),
        )
        emitted = []
        monkeypatch.setattr(
            "ee.usage.services.emitter.emit",
            lambda event, *a, **kw: emitted.append(event),
        )
        refusal = InputTooLargeNotSent()

        from structlog.testing import capture_logs

        with (
            capture_logs() as logs,
            patch("evaluations.engine.run_eval", side_effect=refusal),
        ):
            with pytest.raises(evaluations.StandaloneEvaluationError) as raised:
                evaluations._run_eval(eval_template, inputs, None, user, workspace)

        # The user's input is too large: a coded warning, not an error per call.
        assert [e for e in logs if e["log_level"] in ("error", "critical")] == []
        assert [
            e["log_level"]
            for e in logs
            if e.get("error_code") == "input_too_large_not_sent"
        ] == ["warning"]
        assert log_row.status == APICallStatusChoices.ERROR.value
        assert log_row.deducted_cost == 0
        assert json.loads(log_row.config)["output"]["reason"] == str(refusal)
        assert emitted == []
        assert str(raised.value) == str(refusal)

    def test_success_without_billing_keeps_result_and_skips_log_updates(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from sdk.utils import evaluations

        inputs = {"input": "test input", "output": "test output"}
        with (
            patch(
                "evaluations.engine.run_eval", return_value=standalone_eval_result
            ) as run,
            patch.object(evaluations, "json") as log_json,
        ):
            result = evaluations._run_eval(eval_template, inputs, None, user, workspace)

        run.assert_called_once()
        # An agent evaluator's tools run as the signed-in user.
        assert run.call_args.args[0].actor_user_id == str(user.id)
        assert result == {
            "data": inputs,
            "failure": None,
            "reason": "Evaluation completed",
            "runtime": 0.1,
            "model": None,
            "metrics": [],
            "metadata": {"test": "success"},
            "output": "score",
            "value": 1.0,
        }
        log_json.loads.assert_not_called()
        log_json.dumps.assert_not_called()
        assert "ee.usage.services.metering" in standalone_billing_unavailable
        assert "ee.usage.services.config" in standalone_billing_unavailable

    @pytest.mark.parametrize(
        ("verdict", "expected"),
        [
            pytest.param(None, None, id="missing"),
            pytest.param("Failed", "Failed", id="failed"),
            pytest.param("Passed", "Passed", id="passed"),
            # Falsy verdicts keep the "" shape the gateway rejects.
            pytest.param(False, "", id="false"),
            pytest.param(0.0, "", id="zero-score"),
        ],
    )
    def test_protect_returns_a_missing_verdict_as_none(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
        verdict,
        expected,
    ):
        from dataclasses import replace

        from sdk.utils import evaluations

        result = replace(standalone_eval_result, value=verdict)
        with patch("evaluations.engine.run_eval", return_value=result) as run:
            formatted = evaluations._run_protect(
                {"input": "test input"},
                {},
                False,
                eval_template.eval_id,
                user,
                "sdk-eval-id",
                workspace=workspace,
            )

        run.assert_called_once()
        assert run.call_args.args[0].actor_user_id == str(user.id)
        # A missing verdict stays None, never "", so clients can tell
        # "no verdict" apart from a value.
        assert formatted["output"] == expected
        assert type(formatted["output"]) is type(expected)
        assert formatted["eval_id"] == "sdk-eval-id"

    def test_protect_logs_a_missing_verdict_as_none(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from dataclasses import replace

        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        log_row = Mock(
            status=APICallStatusChoices.PROCESSING.value,
            config=json.dumps({"source": "standalone_v2"}),
        )
        bill = Mock(return_value=log_row)
        monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", bill)
        result = replace(standalone_eval_result, value=None)

        with patch("evaluations.engine.run_eval", return_value=result) as run:
            formatted = evaluations._run_protect(
                {"input": "test input"},
                {},
                False,
                eval_template.eval_id,
                user,
                "sdk-eval-id",
                workspace=workspace,
            )

        bill.assert_called_once()
        run.assert_called_once()
        assert formatted["output"] is None
        logged = json.loads(log_row.config)["output"]
        assert logged == {"output": None, "reason": "Evaluation completed"}
        assert logged["output"] is None
        assert log_row.status == APICallStatusChoices.SUCCESS.value
        log_row.save.assert_called_once_with()

    @pytest.mark.parametrize("upstream_unavailable", [True, False])
    def test_protect_keeps_an_upstream_unavailable_error_and_logs_it(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
        upstream_unavailable,
    ):
        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        log_row = Mock(
            status=APICallStatusChoices.PROCESSING.value,
            config=json.dumps({"source": "standalone_v2"}),
        )
        bill = Mock(return_value=log_row)
        monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", bill)
        error = (
            UpstreamUnavailableError("gateway unreachable (synthetic)")
            if upstream_unavailable
            else RuntimeError("Evaluation engine failed")
        )
        expected = (UpstreamUnavailableError, evaluations.StandaloneEvaluationError)

        from structlog.testing import capture_logs

        with (
            capture_logs() as logs,
            patch("evaluations.engine.run_eval", side_effect=error),
        ):
            with pytest.raises(expected) as raised:
                evaluations._run_protect(
                    {"input": "test input"},
                    {},
                    False,
                    eval_template.eval_id,
                    user,
                    "sdk-eval-id",
                    workspace=workspace,
                )

        errors = [e for e in logs if e["log_level"] in ("error", "critical")]
        if upstream_unavailable:
            # Not wrapped, so the view can answer 503 instead of 500.
            assert raised.value is error
            # No response from the gateway is not a server bug: a warning,
            # never an error-level record that alerts like one.
            assert errors == []
            assert [
                e["log_level"]
                for e in logs
                if e["event"] == "protect_eval_upstream_unavailable"
            ] == ["warning"]
        else:
            assert type(raised.value) is evaluations.StandaloneEvaluationError
            assert raised.value.args == (error,)
            assert any(e["event"].startswith("Protect Eval | Failed") for e in errors)
        assert log_row.status == APICallStatusChoices.ERROR.value
        from model_hub.views.utils.evals import failed_evaluation_reason

        assert json.loads(log_row.config)["output"] == {
            "output": None,
            "reason": failed_evaluation_reason(error),
        }
        log_row.save.assert_called_once_with()


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalStructureAPI:
    """Tests for /sdk/api/v1/eval/<eval_id>/ endpoint."""

    def test_get_eval_structure_unauthenticated(self, api_client, db):
        """Unauthenticated request fails.

        NOTE: Due to missing permission_classes on view, validation runs first.
        Returns 400 for validation errors before authentication fails.
        This is a known bug - should return 401/403.
        """
        # Use a known eval_id (doesn't need to exist for auth test)
        response = api_client.get("/sdk/api/v1/eval/123/")
        # 400 is current behavior (validation error before auth check)
        # Should return 401/403 if proper permission_classes were added
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_get_eval_structure_with_jwt(self, auth_client, eval_template):
        """JWT authenticated user can get eval structure."""
        response = auth_client.get(f"/sdk/api/v1/eval/{eval_template.eval_id}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data.get("result", data)
        assert result["eval_id"] == eval_template.eval_id
        assert result["name"] == eval_template.name

    def test_get_eval_structure_with_api_key(self, sdk_client, eval_template):
        """API key authenticated request can get eval structure."""
        response = sdk_client.get(f"/sdk/api/v1/eval/{eval_template.eval_id}/")
        assert response.status_code == status.HTTP_200_OK

    def test_get_eval_structure_not_found(self, auth_client):
        """Returns error for non-existent eval_id."""
        # eval_id is an integer field, so use a non-existent integer
        response = auth_client.get("/sdk/api/v1/eval/999999999/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_eval_structure_response_format(self, auth_client, eval_template):
        """Response includes expected fields."""
        response = auth_client.get(f"/sdk/api/v1/eval/{eval_template.eval_id}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data.get("result", data)
        expected_fields = ["id", "name", "description", "eval_id", "config", "owner"]
        for field in expected_fields:
            assert field in result


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalsAPI:
    """Tests for /sdk/api/v1/get-evals/ endpoint."""

    def test_get_evals_unauthenticated(self, api_client):
        """Unauthenticated request fails.

        NOTE: Currently returns 500 due to missing permission_classes on view.
        Should return 401/403. This is a known bug.
        """
        response = api_client.get("/sdk/api/v1/get-evals/")
        # 500 is current buggy behavior - should be 401/403
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_get_evals_authenticated(self, auth_client, eval_template):
        """Authenticated user can list evals."""
        response = auth_client.get("/sdk/api/v1/get-evals/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data.get("result", data)
        assert isinstance(result, list)

    def test_get_evals_with_api_key(self, sdk_client, eval_template):
        """API key authenticated request can list evals."""
        response = sdk_client.get("/sdk/api/v1/get-evals/")
        assert response.status_code == status.HTTP_200_OK

    def test_get_evals_includes_system_templates(self, auth_client, eval_template):
        """Response includes system templates (organization=None)."""
        response = auth_client.get("/sdk/api/v1/get-evals/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data.get("result", data)
        # Should include our test template
        names = [e["name"] for e in result]
        assert eval_template.name in names


@pytest.mark.integration
@pytest.mark.api
class TestStandaloneEvalV1API:
    """Tests for /sdk/api/v1/eval/ endpoint (v1)."""

    def test_standalone_eval_unauthenticated(self, api_client):
        """Unauthenticated request fails.

        NOTE: Currently returns 500 due to missing permission_classes on view.
        Should return 401/403. This is a known bug.
        """
        response = api_client.post(
            "/sdk/api/v1/eval/",
            {"inputs": [{"input": "test"}], "config": {"1": {}}},
            format="json",
        )
        # 500 is current buggy behavior - should be 401/403
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_standalone_eval_missing_inputs(self, auth_client):
        """Request without inputs fails."""
        response = auth_client.post(
            "/sdk/api/v1/eval/",
            {"config": {"1": {}}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_standalone_eval_empty_inputs(self, auth_client):
        """Request with empty inputs fails."""
        response = auth_client.post(
            "/sdk/api/v1/eval/",
            {"inputs": [], "config": {"1": {}}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_standalone_eval_missing_config(self, auth_client):
        """Request without config fails."""
        response = auth_client.post(
            "/sdk/api/v1/eval/",
            {"inputs": [{"input": "test"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_standalone_eval_invalid_eval_id(self, auth_client):
        """Request with non-numeric eval_id in config fails."""
        response = auth_client.post(
            "/sdk/api/v1/eval/",
            {"inputs": [{"input": "test"}], "config": {"not_a_number": {}}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize(
        ("upstream_unavailable", "expected_status", "expected_code"),
        [
            (True, status.HTTP_503_SERVICE_UNAVAILABLE, "service_unavailable"),
            (False, status.HTTP_500_INTERNAL_SERVER_ERROR, "server_error"),
        ],
    )
    def test_protect_upstream_unavailable_is_503_and_other_errors_stay_500(
        self,
        sdk_client,
        eval_template,
        upstream_unavailable,
        expected_status,
        expected_code,
    ):
        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )

        error = (
            UpstreamUnavailableError("gateway unreachable (synthetic)")
            if upstream_unavailable
            else RuntimeError("Evaluation engine failed")
        )
        with (
            patch("tfc.ee_gates.turing_oss_gate_response", return_value=None),
            patch("sdk.views.evaluations._run_protect", side_effect=error),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/eval/",
                {
                    "inputs": [{"input": "hello"}],
                    "config": {str(eval_template.eval_id): {}},
                },
                format="json",
            )

        assert response.status_code == expected_status, response.data
        assert response.data["code"] == expected_code
        # The internal error text is never sent to the caller.
        assert str(error) not in str(response.data)

    def test_protect_failure_logs_only_the_class(self, auth_client, eval_template):
        """The view's catch-all keeps the judge's text out of the logs."""
        from structlog.testing import capture_logs

        from sdk.utils.evaluations import StandaloneEvaluationError

        error = StandaloneEvaluationError(f"provider replied 500: {MARKER}")

        with (
            capture_logs() as logs,
            patch("tfc.ee_gates.turing_oss_gate_response", return_value=None),
            patch("sdk.views.evaluations._run_protect", side_effect=error),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = auth_client.post(
                "/sdk/api/v1/eval/",
                {
                    "inputs": [{"input": "test"}],
                    "config": {str(eval_template.eval_id): {}},
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert MARKER not in repr(logs)
        assert MARKER not in response.content.decode()
        [failed] = [e for e in logs if e["event"] == "sdk_standalone_eval_failed"]
        assert failed["error_type"] == "StandaloneEvaluationError"
        assert not [e for e in logs if e.get("exc_info")]


@pytest.mark.integration
@pytest.mark.api
class TestStandaloneEvalV2API:
    """Tests for /sdk/api/v1/new-eval/ endpoint (v2)."""

    def test_new_eval_get_unauthenticated(self, api_client):
        """Unauthenticated GET request fails.

        NOTE: Currently returns 500 due to missing permission_classes on view.
        Should return 401/403. This is a known bug.
        """
        response = api_client.get("/sdk/api/v1/new-eval/?eval_id=123")
        # 500 is current buggy behavior - should be 401/403
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_new_eval_get_missing_eval_id(self, auth_client):
        """GET request without eval_id fails."""
        response = auth_client.get("/sdk/api/v1/new-eval/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_new_eval_get_invalid_eval_id(self, auth_client):
        """GET request with non-existent eval_id fails."""
        response = auth_client.get(
            "/sdk/api/v1/new-eval/?eval_id=00000000-0000-0000-0000-000000000000"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_new_eval_post_unauthenticated(self, api_client):
        """Unauthenticated POST request fails.

        NOTE: Currently returns 500 due to missing permission_classes on view.
        Should return 401/403. This is a known bug.
        """
        response = api_client.post(
            "/sdk/api/v1/new-eval/",
            {"eval_name": "Test", "inputs": {"input": "test"}},
            format="json",
        )
        # 500 is current buggy behavior - should be 401/403
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_new_eval_post_missing_eval_name(self, auth_client):
        """POST request without eval_name fails."""
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {"inputs": {"input": "test"}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_new_eval_post_invalid_eval_name(self, auth_client):
        """POST request with non-existent eval_name fails."""
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {"eval_name": "NonExistentEval", "inputs": {"input": "test"}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_new_eval_post_rejects_invalid_function_param(
        self, auth_client, function_param_eval_template
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": function_param_eval_template.name,
                "inputs": {
                    "hypothesis": '["A", "B"]',
                    "reference": '["A", "C"]',
                },
                "config": {"params": {"k": 0}},
                "is_async": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "k must be >= 1" in str(response.json())

    def test_new_eval_post_rejects_unknown_function_param(
        self, auth_client, function_param_eval_template
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": function_param_eval_template.name,
                "inputs": {
                    "hypothesis": '["A", "B"]',
                    "reference": '["A", "C"]',
                },
                "config": {"params": {"n": 2}},
                "is_async": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Unknown function params: n" in str(response.json())

    def test_new_eval_post_rejects_double_negative_integer_with_clean_400(
        self, auth_client, function_param_eval_template
    ):
        response = auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": function_param_eval_template.name,
                "inputs": {
                    "hypothesis": '["A", "B"]',
                    "reference": '["A", "C"]',
                },
                "config": {"params": {"k": "--5"}},
                "is_async": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "k must be an integer" in str(response.json())

    def _post_failing_engine(self, sdk_client, eval_template, engine_error):
        with (
            patch("evaluations.engine.run_eval", side_effect=engine_error) as run,
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": eval_template.name,
                    "inputs": {"input": "test input", "output": "test output"},
                    "is_async": False,
                },
                format="json",
            )
        run.assert_called_once()
        return response

    def test_new_eval_engine_error_without_billing_returns_a_fixed_reason(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        from model_hub.models.evaluation import Evaluation
        from model_hub.views.utils.evals import EVALUATION_FAILED_REASON

        engine_error = RuntimeError(f"provider replied 500: {MARKER}")
        response = self._post_failing_engine(sdk_client, eval_template, engine_error)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.json() == {
            "status": False,
            "type": "validation_error",
            "code": "invalid",
            "detail": EVALUATION_FAILED_REASON,
            "message": EVALUATION_FAILED_REASON,
            "error": EVALUATION_FAILED_REASON,
            "result": EVALUATION_FAILED_REASON,
        }
        assert MARKER not in response.content.decode()
        assert "ee.usage.services.metering" in standalone_billing_unavailable
        assert not Evaluation.objects.filter(eval_template=eval_template).exists()

    def test_new_eval_missing_input_message_is_returned_as_it_is(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        message = (
            "Missing required input(s) for eval: output. Required keys: "
            "['input', 'output']. Optional keys: []. Mapped inputs: ['input']. "
            "Map each missing key to a field in this evaluator's variable mapping."
        )
        response = self._post_failing_engine(
            sdk_client, eval_template, ValueError(message)
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.json()["message"] == message

    def test_an_input_check_message_is_returned_as_it_is(self):
        """The backend's own input check is not a judge error: its text stays."""
        from sdk.utils.evaluations import StandaloneEvaluationError
        from sdk.views.evaluations import _standalone_error_response
        from tfc.utils.general_methods import GeneralMethods

        error = StandaloneEvaluationError("No input received for 'input'.")

        response = _standalone_error_response(GeneralMethods(), error)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["message"] == "No input received for 'input'."

    def test_new_eval_post_async_persists_function_params(
        self,
        auth_client,
        function_param_eval_template,
        django_capture_on_commit_callbacks,
    ):
        from model_hub.models.evaluation import Evaluation

        with (
            patch("tfc.temporal.evaluations.start_evaluation_workflow") as mock_start,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": function_param_eval_template.name,
                    "inputs": {
                        "hypothesis": '["A", "B"]',
                        "reference": '["A", "C"]',
                    },
                    "config": {"params": {"k": 4}},
                    "is_async": True,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        result = payload.get("result", [])
        assert isinstance(result, list) and len(result) == 1
        evals = result[0].get("evaluations", [])
        assert len(evals) == 1

        eval_id = evals[0].get("eval_id")
        assert eval_id is not None

        evaluation = Evaluation.objects.get(id=eval_id)
        assert evaluation.eval_config.get("params", {}).get("k") == 4
        mock_start.assert_called_once()

    def _post_async_eval(self, auth_client, template):
        return auth_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": template.name,
                "inputs": {"hypothesis": '["A", "B"]', "reference": '["A", "C"]'},
                "config": {"params": {"k": 4}},
                "is_async": True,
            },
            format="json",
        )

    def test_new_eval_post_async_start_failure_marks_failed(
        self,
        auth_client,
        function_param_eval_template,
        django_capture_on_commit_callbacks,
    ):
        from model_hub.models.evaluation import Evaluation, StatusChoices
        from sdk.utils.async_evaluations import START_FAILURE_MESSAGE

        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_workflow",
                side_effect=RuntimeError("temporal down: secret-host:7233"),
            ),
            patch("sdk.utils.async_evaluations.workflow_state", return_value="absent"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self._post_async_eval(auth_client, function_param_eval_template)

        assert response.status_code == status.HTTP_200_OK
        evals = response.json()["result"][0]["evaluations"]
        assert len(evals) == 1
        eval_id = evals[0]["eval_id"]
        assert eval_id is not None

        evaluation = Evaluation.objects.get(id=eval_id)
        assert evaluation.status == StatusChoices.FAILED
        assert evaluation.error_message == START_FAILURE_MESSAGE
        assert "temporal down" not in evaluation.error_message

        get_response = auth_client.get(f"/sdk/api/v1/new-eval/?eval_id={eval_id}")
        assert get_response.status_code == status.HTTP_200_OK
        body = get_response.json()["result"]
        assert body["eval_status"] == StatusChoices.FAILED
        assert body["result"]["error_message"] == START_FAILURE_MESSAGE

    def test_new_eval_post_async_start_failure_keeps_non_pending_row(
        self,
        auth_client,
        function_param_eval_template,
        django_capture_on_commit_callbacks,
    ):
        from model_hub.models.evaluation import Evaluation, StatusChoices

        def start_then_fail(evaluation_id):
            # Simulate a worker that already moved the row on before the
            # start call surfaced an error.
            Evaluation.objects.filter(id=evaluation_id).update(
                status=StatusChoices.PROCESSING
            )
            raise RuntimeError("start raised after reaching temporal")

        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_workflow",
                side_effect=start_then_fail,
            ),
            patch("sdk.utils.async_evaluations.workflow_state", return_value="absent"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self._post_async_eval(auth_client, function_param_eval_template)

        assert response.status_code == status.HTTP_200_OK
        eval_id = response.json()["result"][0]["evaluations"][0]["eval_id"]
        evaluation = Evaluation.objects.get(id=eval_id)
        assert evaluation.status == StatusChoices.PROCESSING
        assert not evaluation.error_message

    @pytest.mark.parametrize(
        "state,expected",
        [("running", "pending"), ("unknown", "pending"), ("absent", "failed")],
    )
    def test_new_eval_post_async_start_failure_depends_on_workflow_state(
        self,
        auth_client,
        function_param_eval_template,
        django_capture_on_commit_callbacks,
        state,
        expected,
    ):
        from model_hub.models.evaluation import Evaluation

        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_workflow",
                side_effect=TimeoutError("start timed out after acceptance"),
            ),
            patch("sdk.utils.async_evaluations.workflow_state", return_value=state),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self._post_async_eval(auth_client, function_param_eval_template)

        assert response.status_code == status.HTTP_200_OK
        eval_id = response.json()["result"][0]["evaluations"][0]["eval_id"]
        assert Evaluation.objects.get(id=eval_id).status == expected

    def test_ambiguous_start_runs_once_and_completes(
        self,
        auth_client,
        function_param_eval_template,
        django_capture_on_commit_callbacks,
    ):
        """Start raises but the workflow is running: the row stays PENDING (a
        client has no reason to retry), the activity then runs the evaluation
        exactly once and the row ends COMPLETED with no error message.

        The charge happens inside sdk.utils.evaluations._run_eval, so a single
        call to a spy there is the one-charge assertion.
        """
        from model_hub.models.evaluation import Evaluation, StatusChoices
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_workflow",
                side_effect=TimeoutError("start timed out after acceptance"),
            ),
            patch("sdk.utils.async_evaluations.workflow_state", return_value="running"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self._post_async_eval(auth_client, function_param_eval_template)

        assert response.status_code == status.HTTP_200_OK
        eval_id = response.json()["result"][0]["evaluations"][0]["eval_id"]
        assert eval_id is not None

        get_response = auth_client.get(f"/sdk/api/v1/new-eval/?eval_id={eval_id}")
        assert get_response.json()["result"]["eval_status"] == StatusChoices.PENDING

        eval_result = {
            "data": {"score": 1},
            "reason": "ok",
            "runtime": 1,
            "model": "test-model",
            "metrics": [],
            "metadata": {},
            "output": "score",
            "value": 1,
        }
        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch(
                "sdk.utils.evaluations._run_eval", return_value=eval_result
            ) as charged,
            patch("tracer.utils.inline_evals.trigger_inline_eval"),
        ):
            result = _run_single_evaluation_sync(eval_id)

        assert result["status"] == StatusChoices.COMPLETED
        charged.assert_called_once()
        assert (
            Evaluation.objects.filter(
                eval_template=function_param_eval_template
            ).count()
            == 1
        )
        evaluation = Evaluation.objects.get(id=eval_id)
        assert evaluation.status == StatusChoices.COMPLETED
        assert not evaluation.error_message

    def _make_row(self, user, template, **fields):
        from model_hub.models.evaluation import Evaluation

        return Evaluation.objects.create(
            user=user,
            organization=user.organization,
            eval_template=template,
            input_data={"hypothesis": '["A"]', "reference": '["A"]'},
            **fields,
        )

    def test_activity_clears_stale_error_message_on_completion(
        self, user, function_param_eval_template
    ):
        from model_hub.models.evaluation import StatusChoices
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        row = self._make_row(
            user, function_param_eval_template, error_message="stale message"
        )
        eval_result = {
            "data": {"score": 1},
            "reason": "ok",
            "runtime": 1,
            "model": "test-model",
            "metrics": [],
            "metadata": {},
            "output": "score",
            "value": 1,
        }
        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch("sdk.utils.evaluations._run_eval", return_value=eval_result),
            patch("tracer.utils.inline_evals.trigger_inline_eval"),
        ):
            result = _run_single_evaluation_sync(str(row.id))

        assert result["status"] == StatusChoices.COMPLETED
        row.refresh_from_db()
        assert row.status == StatusChoices.COMPLETED
        assert row.error_message is None

    def test_activity_skips_row_already_failed_by_reconciler(
        self, user, function_param_eval_template
    ):
        from model_hub.models.evaluation import StatusChoices
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        message = "The evaluation did not start. Please retry."
        row = self._make_row(
            user,
            function_param_eval_template,
            status=StatusChoices.FAILED,
            error_message=message,
        )
        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch("sdk.utils.evaluations._run_eval") as charged,
            patch("tracer.utils.inline_evals.trigger_inline_eval"),
        ):
            result = _run_single_evaluation_sync(str(row.id))

        assert result == {"evaluation_id": str(row.id), "status": StatusChoices.FAILED}
        charged.assert_not_called()
        row.refresh_from_db()
        assert row.status == StatusChoices.FAILED
        assert row.error_message == message

    def test_start_failure_marks_row_in_other_workspace(
        self, user, organization, function_param_eval_template
    ):
        """The FAILED update must not depend on the current workspace context."""
        from accounts.models.workspace import Workspace
        from model_hub.models.evaluation import Evaluation, StatusChoices
        from sdk.utils.async_evaluations import _start_evaluation_workflow_safely

        row_ws = Workspace.objects.create(
            name="row-ws", organization=organization, is_default=False, created_by=user
        )
        other_ws = Workspace.objects.create(
            name="ctx-ws", organization=organization, is_default=False, created_by=user
        )
        evaluation = Evaluation.no_workspace_objects.create(
            user=user,
            organization=organization,
            workspace=row_ws,
            eval_template=function_param_eval_template,
            input_data={},
        )
        with (
            patch(
                "tfc.temporal.evaluations.start_evaluation_workflow",
                side_effect=RuntimeError("down"),
            ),
            patch("sdk.utils.async_evaluations.workflow_state", return_value="absent"),
            patch("tfc.utils.base_model.get_current_workspace", return_value=other_ws),
        ):
            _start_evaluation_workflow_safely(str(evaluation.id))

        assert (
            Evaluation.no_workspace_objects.get(id=evaluation.id).status
            == StatusChoices.FAILED
        )

    def test_new_eval_post_async_start_success_stays_pending(
        self,
        auth_client,
        function_param_eval_template,
        django_capture_on_commit_callbacks,
    ):
        from model_hub.models.evaluation import Evaluation, StatusChoices

        with (
            patch("tfc.temporal.evaluations.start_evaluation_workflow") as mock_start,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self._post_async_eval(auth_client, function_param_eval_template)

        assert response.status_code == status.HTTP_200_OK
        eval_id = response.json()["result"][0]["evaluations"][0]["eval_id"]
        mock_start.assert_called_once()
        evaluation = Evaluation.objects.get(id=eval_id)
        assert evaluation.status == StatusChoices.PENDING
        assert not evaluation.error_message


def _processing_row(config=None):
    from tfc.constants.api_calls import APICallStatusChoices

    return Mock(
        status=APICallStatusChoices.PROCESSING.value,
        config=json.dumps(
            config if config is not None else {"source": "standalone_v2"}
        ),
    )


@pytest.mark.integration
@pytest.mark.api
class TestStandaloneEvalV2ErrorMapping:
    """Failures outside the engine's own wrap give typed 4xx, or a logged 500
    with the cost row ended in ERROR, never PROCESSING."""

    def _post(self, sdk_client, eval_template):
        with patch("sdk.views.evaluations.track_mixpanel_event_in_background"):
            return sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": eval_template.name,
                    "inputs": {"input": "test input", "output": "test output"},
                    "is_async": False,
                },
                format="json",
            )

    def test_missing_eval_type_id_is_a_typed_400_before_any_cost_row(
        self, user, workspace, eval_template, standalone_billing_unavailable
    ):
        from sdk.utils import evaluations

        eval_template.config = {"required_keys": ["input", "output"]}
        bill = Mock()
        with (
            patch.object(evaluations, "log_and_deduct_cost_for_api_request", bill),
            patch("evaluations.engine.run_eval") as run,
        ):
            with pytest.raises(evaluations.StandaloneEvalRequestError) as raised:
                evaluations._run_eval(
                    eval_template,
                    {"input": "a", "output": "b"},
                    None,
                    user,
                    workspace,
                )

        assert raised.value.status_code == 400
        assert raised.value.code == "eval_template_misconfigured"
        bill.assert_not_called()
        run.assert_not_called()

    def test_view_maps_typed_request_error_to_its_status_and_code(
        self, sdk_client, eval_template
    ):
        from sdk.utils.evaluations import StandaloneEvalRequestError

        error = StandaloneEvalRequestError(400, "eval_template_misconfigured", "Fixed.")
        with patch("sdk.views.evaluations._run_standalone_eval", side_effect=error):
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        assert body["code"] == "eval_template_misconfigured"
        assert body["message"] == "Fixed."

    def test_metering_refusal_is_a_typed_402_and_never_runs_the_engine(
        self, sdk_client, eval_template, standalone_billing_unavailable, monkeypatch
    ):
        from sdk.utils import evaluations

        row = Mock(status="insufficient_credits", config="{}")
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        with patch("evaluations.engine.run_eval") as run:
            response = self._post(sdk_client, eval_template)

        run.assert_not_called()
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        body = response.json()
        assert body["code"] == "insufficient_credits"
        assert "API call not allowed" not in json.dumps(body)

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param(None, id="metering-swallowed-error"),
            pytest.param(Mock(status="error", config="{}"), id="unexpected-status"),
        ],
    )
    def test_metering_server_faults_stay_a_logged_500(
        self,
        sdk_client,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
        row,
    ):
        from sdk.utils import evaluations

        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        with patch("evaluations.engine.run_eval") as run:
            response = self._post(sdk_client, eval_template)

        run.assert_not_called()
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.json()["code"] == "server_error"

    def test_unknown_template_name_is_a_typed_400(self, sdk_client, eval_template):
        with patch("sdk.views.evaluations.track_mixpanel_event_in_background"):
            response = sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": "No Such Eval Template",
                    "inputs": {"input": "a", "output": "b"},
                    "is_async": False,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == "eval_not_found"
        assert body["message"] == "Evaluation template not found."

    def test_ambiguous_template_name_is_a_typed_400(self, sdk_client, eval_template):
        from model_hub.models.evals_metric import EvalTemplate

        # A second global template with the same name: the real lookup
        # (serializer and view) now matches two rows.
        twin = EvalTemplate.all_objects.create(
            name=eval_template.name,
            description="duplicate",
            eval_id=999004,
            eval_tags=["test"],
            config=dict(eval_template.config),
            owner="system",
        )
        EvalTemplate.all_objects.filter(pk=twin.pk).update(
            organization=None, workspace=None
        )

        response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == "eval_ambiguous"
        assert body["message"] == "More than one evaluation template matches this name."

    def test_metering_resource_limit_is_a_typed_402(
        self, sdk_client, eval_template, standalone_billing_unavailable, monkeypatch
    ):
        from sdk.utils import evaluations

        row = Mock(status="resource_limit", config="{}")
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        with patch("evaluations.engine.run_eval") as run:
            response = self._post(sdk_client, eval_template)

        run.assert_not_called()
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["code"] == "resource_limit"

    def test_mark_log_row_error_never_raises_when_save_raises(self):
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        row = _processing_row()
        row.save.side_effect = RuntimeError("db down")

        evaluations._mark_log_row_error(row, "reason")  # must not raise

        assert row.status == APICallStatusChoices.ERROR.value
        assert row.save.call_count == 2  # config write, then status-only fallback

    def test_a_failed_cost_row_save_does_not_log_the_judge_text(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
    ):
        """The save error is raised inside the judge's handler, so it chains it."""
        from structlog.testing import capture_logs

        from sdk.utils import evaluations

        row = _processing_row()
        row.save.side_effect = RuntimeError("db down")
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        engine_error = RuntimeError(f"provider replied 500: {MARKER}")

        with (
            capture_logs() as logs,
            patch("evaluations.engine.run_eval", side_effect=engine_error),
        ):
            with pytest.raises(evaluations.StandaloneEvaluationError):
                evaluations._run_eval(
                    eval_template, {"input": "a", "output": "b"}, None, user, workspace
                )

        events = {e["event"] for e in logs}
        assert "Standalone Eval | Could not record error on cost row" in events
        assert "Standalone Eval | Could not save ERROR status" in events
        assert MARKER not in repr(logs)
        assert not [e for e in logs if e.get("exc_info")]

    def test_engine_error_with_failing_row_save_is_still_the_typed_400(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
    ):
        from sdk.utils import evaluations

        row = _processing_row()
        row.save.side_effect = RuntimeError("db down")
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        engine_error = RuntimeError("Evaluation engine failed")
        with patch("evaluations.engine.run_eval", side_effect=engine_error):
            with pytest.raises(evaluations.StandaloneEvaluationError):
                evaluations._run_eval(
                    eval_template, {"input": "a", "output": "b"}, None, user, workspace
                )

    def test_batched_post_engine_failure_ends_row_in_error(
        self,
        sdk_client,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        # Unreadable config makes the post-engine block fail on the first item.
        rows = [
            Mock(status=APICallStatusChoices.PROCESSING.value, config="not json"),
            Mock(status=APICallStatusChoices.PROCESSING.value, config="not json"),
        ]
        bill = Mock(side_effect=rows)
        monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", bill)
        with (
            patch("evaluations.engine.run_eval", return_value=standalone_eval_result),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": eval_template.name,
                    "inputs": {"input": ["a", "b"], "output": ["c", "d"]},
                    "is_async": False,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.json()["code"] == "server_error"
        # The batch stops at the failing item; its row is ERROR, never
        # PROCESSING, and no later row was created.
        assert rows[0].status == APICallStatusChoices.ERROR.value
        assert bill.call_count == 1
        assert rows[1].status == APICallStatusChoices.PROCESSING.value

    def test_bare_evaluation_denied_is_a_typed_refusal_not_a_500(
        self, sdk_client, eval_template
    ):
        from tfc.utils.evaluation_denials import EvaluationDenied

        denial = EvaluationDenied("Evaluation refused.", code="policy_denied")
        with patch("sdk.views.evaluations._run_standalone_eval", side_effect=denial):
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        body = response.json()
        assert body["code"] == "policy_denied"
        assert body["message"] == "Evaluation refused."

    def test_non_json_result_is_saved_with_default_str_never_processing(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from dataclasses import replace
        from decimal import Decimal

        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        row = _processing_row()
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        result = replace(
            standalone_eval_result,
            data={"input": {"a"}, "cost": Decimal("1.5")},
            metrics=[Decimal("2")],
        )
        with patch("evaluations.engine.run_eval", return_value=result):
            evaluations._run_eval(
                eval_template, {"input": "a", "output": "b"}, None, user, workspace
            )

        assert row.status == APICallStatusChoices.SUCCESS.value
        logged = json.loads(row.config)
        assert logged["input"]["cost"] == "1.5"
        assert logged["output"]["reason"] == "Evaluation completed"

    def test_failure_recording_result_ends_row_in_error_and_returns_500(
        self,
        sdk_client,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        # A config that cannot be parsed makes the post-engine block fail.
        row = Mock(status=APICallStatusChoices.PROCESSING.value, config="not json")
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        with patch("evaluations.engine.run_eval", return_value=standalone_eval_result):
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.json()["code"] == "server_error"
        assert row.status == APICallStatusChoices.ERROR.value
        row.save.assert_called()

    def test_engine_error_with_unreadable_row_config_still_a_typed_400(
        self,
        user,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        monkeypatch,
    ):
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        row = Mock(status=APICallStatusChoices.PROCESSING.value, config="not json")
        monkeypatch.setattr(
            evaluations, "log_and_deduct_cost_for_api_request", Mock(return_value=row)
        )
        engine_error = RuntimeError("Evaluation engine failed")
        with patch("evaluations.engine.run_eval", side_effect=engine_error):
            with pytest.raises(evaluations.StandaloneEvaluationError):
                evaluations._run_eval(
                    eval_template, {"input": "a", "output": "b"}, None, user, workspace
                )

        assert row.status == APICallStatusChoices.ERROR.value
        row.save.assert_called()


def _make_template(name, eval_id, organization=None, workspace=None):
    """A template in an exact org/workspace scope. bulk_create skips save(), so
    neither the name checks in clean() nor the create-time signal that fills
    nullable scope fields run; the scope is then set explicitly.

    The update goes through no_workspace_objects: all_objects is filtered by
    the workspace context the user fixture sets, which hides the new unscoped
    row, so the update would match nothing and leave it global."""
    from model_hub.models.evals_metric import EvalTemplate

    (template,) = EvalTemplate.all_objects.bulk_create(
        [
            EvalTemplate(
                name=name,
                description="scope test",
                eval_id=eval_id,
                eval_tags=["test"],
                config={
                    "eval_type_id": "TestEval",
                    "required_keys": ["input", "output"],
                    "optional_keys": [],
                },
                owner="user",
            )
        ]
    )
    updated = EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=organization, workspace=workspace
    )
    assert updated == 1
    template.refresh_from_db()
    return template


@pytest.fixture
def org_b_request(user, workspace):
    """Keep the API key, membership and workspace in B, with a legacy FK to A."""
    from accounts.models import Organization, User

    legacy_org = Organization.objects.create(name="Org A")
    User.objects.filter(pk=user.pk).update(organization=legacy_org)
    user.refresh_from_db()
    return workspace.organization


@pytest.mark.integration
@pytest.mark.api
class TestStandaloneEvalV2OrganizationScope:
    """The view and serializer scope the template on the same organization:
    request.organization first, then user.organization."""

    def _post(self, sdk_client, name, inputs=None):
        return sdk_client.post(
            "/sdk/api/v1/new-eval/",
            {
                "eval_name": name,
                "inputs": inputs or {"input": "a", "output": "b"},
                "is_async": False,
            },
            format="json",
        )

    @pytest.mark.parametrize(
        "inputs",
        [
            pytest.param({"input": "a", "output": "b"}, id="single"),
            pytest.param({"input": ["a"], "output": ["b"]}, id="batch"),
        ],
    )
    def test_template_of_the_request_organization_is_accepted(
        self, sdk_client, user, workspace, org_b_request, standalone_eval_result, inputs
    ):
        from ee.usage.services import metering

        assert user.organization != org_b_request
        template = _make_template(
            "Org B Only Eval", 999101, organization=org_b_request, workspace=workspace
        )

        with (
            patch.object(metering, "check_usage", wraps=metering.check_usage) as check,
            patch(
                "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
                return_value=_processing_row(),
            ) as bill,
            patch(
                "evaluations.engine.run_eval", return_value=standalone_eval_result
            ) as run,
        ):
            response = self._post(sdk_client, template.name, inputs)

        assert response.status_code == status.HTTP_200_OK, response.json()
        bill.assert_called_once()
        assert bill.call_args.kwargs["organization"] == org_b_request
        check.assert_called_once_with(
            str(org_b_request.id), bill.call_args.kwargs["api_call_type"]
        )
        run.assert_called_once()
        assert run.call_args.args[0].organization_id == str(org_b_request.id)

    def test_template_of_only_the_user_organization_is_refused(
        self, sdk_client, user, workspace, org_b_request
    ):
        template = _make_template(
            "Org A Only Eval",
            999102,
            organization=user.organization,
            workspace=workspace,
        )

        response = self._post(sdk_client, template.name)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "eval_not_found"


@pytest.mark.integration
@pytest.mark.api
class TestConfigureEvaluationsAPI:
    """Tests for /sdk/api/v1/configure-evaluations/ endpoint."""

    def test_configure_evaluations_ambiguous_template_name_is_400_not_500(
        self, auth_client, organization, workspace, eval_template
    ):
        _make_template(
            eval_template.name,
            999103,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.post(
            "/sdk/api/v1/configure-evaluations/",
            {
                "eval_config": {
                    "eval_templates": eval_template.name,
                    "inputs": {"input": "a", "output": "b"},
                },
                "platform": "test",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "More than one evaluation template" in str(response.json())

    @staticmethod
    def _post_configure(client, name):
        return client.post(
            "/sdk/api/v1/configure-evaluations/",
            {
                "eval_config": {
                    "eval_templates": name,
                    "inputs": {"input": "a", "output": "b"},
                },
                "platform": "langfuse",
                "custom_eval_name": "configured-eval",
                "langfuse_secret_key": "test-secret",
                "langfuse_public_key": "test-public",
                "langfuse_host": "https://example.invalid",
            },
            format="json",
        )

    @staticmethod
    def _configured_template(organization):
        from tracer.models.external_eval_config import ExternalEvalConfig

        return ExternalEvalConfig.no_workspace_objects.get(
            organization=organization, name="configured-eval"
        ).eval_template

    def test_configure_scopes_templates_to_the_request_organization(
        self, sdk_client, user, workspace, org_b_request
    ):
        assert user.organization != org_b_request
        own = _make_template(
            "Org B Config Eval", 999113, organization=org_b_request, workspace=workspace
        )
        foreign = _make_template(
            "Org A Config Eval", 999114, organization=user.organization
        )

        accepted = self._post_configure(sdk_client, own.name)
        assert accepted.status_code == status.HTTP_200_OK, accepted.json()
        assert self._configured_template(org_b_request) == own

        refused = self._post_configure(sdk_client, foreign.name)
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in str(refused.json())

    def test_configure_uses_callers_template_when_no_workspace(
        self, sdk_client, user, org_b_request, monkeypatch
    ):
        """No workspace on the request and no model-layer scope: another
        organization's same-name template must not be picked or cause a 500."""
        from accounts.authentication import APIKeyAuthentication
        from tfc.middleware.workspace_context import set_workspace_context

        original = APIKeyAuthentication._set_workspace_context

        def without_workspace(self, request, user):
            original(self, request, user)
            request.workspace = None
            set_workspace_context(workspace=None)

        monkeypatch.setattr(
            APIKeyAuthentication, "_set_workspace_context", without_workspace
        )
        assert user.organization != org_b_request
        foreign = _make_template(
            "shared_cfg_name", 999111, organization=user.organization
        )
        refused = self._post_configure(sdk_client, foreign.name)
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in str(refused.json())

        own = _make_template("shared_cfg_name", 999112, organization=org_b_request)
        response = self._post_configure(sdk_client, own.name)

        assert response.status_code == status.HTTP_200_OK, response.json()
        used = self._configured_template(org_b_request)
        assert used.id == own.id
        assert used.id != foreign.id
        assert used.organization_id == org_b_request.id

    def test_configure_system_template_with_workspace_context(
        self, sdk_client, organization, eval_template
    ):
        """A global system template is found by the serializer; the model
        layer's workspace scope never returns global rows, so the old second
        lookup by name failed for it."""
        assert eval_template.organization_id is None

        response = self._post_configure(sdk_client, eval_template.name)

        assert response.status_code == status.HTTP_200_OK, response.json()
        used = self._configured_template(organization)
        assert used.id == eval_template.id
        assert used.config["eval_type_id"] == "TestEval"

    def test_configure_evaluations_unauthenticated(self, api_client):
        """Unauthenticated request fails.

        NOTE: Currently returns 500 due to missing permission_classes on view.
        Should return 401/403. This is a known bug.
        """
        response = api_client.post(
            "/sdk/api/v1/configure-evaluations/",
            {"eval_config": {}, "platform": "test"},
            format="json",
        )
        # 500 is current buggy behavior - should be 401/403
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_configure_evaluations_missing_eval_config(self, auth_client):
        """Request without eval_config fails."""
        response = auth_client.post(
            "/sdk/api/v1/configure-evaluations/",
            {"platform": "test"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_configure_evaluations_missing_platform(self, auth_client):
        """Request without platform fails."""
        response = auth_client.post(
            "/sdk/api/v1/configure-evaluations/",
            {"eval_config": {"eval_templates": "Test", "inputs": {}}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_configure_evaluations_invalid_eval_template(self, auth_client):
        """Request with non-existent eval template fails."""
        response = auth_client.post(
            "/sdk/api/v1/configure-evaluations/",
            {
                "eval_config": {
                    "eval_templates": "NonExistentTemplate",
                    "inputs": {"input": "test"},
                },
                "platform": "test",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


STUB_EVAL_RESULT = {"value": 1.0, "reason": "Evaluation completed", "output": "score"}


@pytest.fixture
def held_mixpanel(monkeypatch):
    """Product analytics (PostHog) on, and every send held until the test
    releases it.

    Records each event as the worker sends it, and spies on the properties the
    view builds, so tests can compare what was sent with what the view meant.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    import analytics.utils as analytics_utils
    from analytics.mixpanel_util import mixpanel_tracker
    from analytics.posthog_util import posthog_tracker
    from sdk.views import evaluations as views

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-mixpanel")
    monkeypatch.setattr(analytics_utils, "_background_sender", pool)
    monkeypatch.setattr(
        analytics_utils,
        "_background_slots",
        threading.BoundedSemaphore(analytics_utils.MIXPANEL_BACKGROUND_BACKLOG),
    )
    state = SimpleNamespace(
        release=threading.Event(), sent=[], built=[], pool=pool, error=None
    )
    lock = threading.Lock()

    def track_event(event_name, properties=None):
        state.release.wait(10)
        with lock:
            state.sent.append((event_name, dict(properties or {})))
        if state.error is not None:
            raise state.error

    real_properties = views.get_mixpanel_properties

    def spy_properties(*args, **kwargs):
        properties = real_properties(*args, **kwargs)
        state.built.append(dict(properties))
        return properties

    def drain():
        state.release.set()
        pool.shutdown(wait=True)
        return state.sent

    state.drain = drain
    # Analytics on, whatever off switch the shell or CI exports.
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)
    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "true")
    monkeypatch.setattr(posthog_tracker, "client", Mock())
    monkeypatch.setattr(mixpanel_tracker, "track_event", track_event)
    monkeypatch.setattr(views, "get_mixpanel_properties", spy_properties)
    yield state
    drain()


def _without_time(sent):
    return [
        (name, {k: v for k, v in props.items() if k != "time"}) for name, props in sent
    ]


@pytest.mark.integration
class TestStandaloneEvalAnalyticsOffRequestPath:
    """The eval response never waits on Mixpanel, and the events still go out."""

    def _post_new_eval(self, sdk_client, eval_template):
        with patch(
            "sdk.views.evaluations._run_standalone_eval",
            return_value=STUB_EVAL_RESULT,
        ):
            return sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": eval_template.name,
                    "inputs": {"input": "test input", "output": "test output"},
                    "is_async": False,
                },
                format="json",
            )

    def test_new_eval_responds_before_mixpanel_then_sends_both_events(
        self, sdk_client, eval_template, held_mixpanel
    ):
        from analytics.utils import MixpanelEvents

        response = self._post_new_eval(sdk_client, eval_template)

        # The response is complete while both sends are still held.
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json() == {
            "status": True,
            "result": [{"evaluations": [STUB_EVAL_RESULT]}],
        }
        assert held_mixpanel.sent == []

        sent = held_mixpanel.drain()
        started, completed = held_mixpanel.built
        assert sorted(_without_time(sent), key=lambda e: e[0]) == sorted(
            [
                (MixpanelEvents.EVAL_RUN_STARTED.value, started),
                (MixpanelEvents.EVAL_RUN_COMPLETED.value, completed),
            ],
            key=lambda e: e[0],
        )
        assert started["count"] == completed["count"] == 1
        assert all(isinstance(props["time"], float) for _, props in sent)

    def test_v1_eval_responds_before_mixpanel_then_sends_both_events(
        self, sdk_client, eval_template, held_mixpanel
    ):
        from analytics.utils import MixpanelEvents

        with (
            patch("tfc.ee_gates.turing_oss_gate_response", return_value=None),
            patch("sdk.views.evaluations._run_protect", return_value=STUB_EVAL_RESULT),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/eval/",
                {
                    "inputs": [{"input": "hello"}],
                    "config": {str(eval_template.eval_id): {}},
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.json() == {
            "status": True,
            "result": [{"evaluations": [STUB_EVAL_RESULT]}],
        }
        assert held_mixpanel.sent == []

        sent = held_mixpanel.drain()
        started, completed = held_mixpanel.built
        assert sorted(_without_time(sent), key=lambda e: e[0]) == sorted(
            [
                (MixpanelEvents.EVAL_RUN_STARTED.value, started),
                (MixpanelEvents.EVAL_RUN_COMPLETED.value, completed),
            ],
            key=lambda e: e[0],
        )
        assert started["eval_id"] == completed["eval_id"] == eval_template.eval_id
        assert started["source"] == "sdk"

    def test_failing_mixpanel_leaves_the_response_unchanged(
        self, sdk_client, eval_template, held_mixpanel
    ):
        from analytics.posthog_util import posthog_tracker

        with patch.object(posthog_tracker, "client", None):
            baseline = self._post_new_eval(sdk_client, eval_template)

        held_mixpanel.error = RuntimeError("mixpanel down")
        held_mixpanel.release.set()
        response = self._post_new_eval(sdk_client, eval_template)
        sent = held_mixpanel.drain()

        assert baseline.status_code == response.status_code == status.HTTP_200_OK
        assert response.json() == baseline.json()
        # The disabled request queued nothing; the failing one tried both.
        assert len(sent) == 2

    @pytest.mark.parametrize(
        ("batched", "is_async", "expected_events"),
        [
            pytest.param(True, False, ("started", "completed"), id="batched-sync"),
            pytest.param(True, True, ("started",), id="batched-async"),
            pytest.param(False, True, (), id="single-async"),
        ],
    )
    def test_new_eval_batched_and_async_branches_queue_their_events(
        self,
        sdk_client,
        eval_template,
        held_mixpanel,
        batched,
        is_async,
        expected_events,
    ):
        from analytics.utils import MixpanelEvents

        names = {
            "started": MixpanelEvents.EVAL_RUN_STARTED.value,
            "completed": MixpanelEvents.EVAL_RUN_COMPLETED.value,
        }
        if batched:
            inputs = {"input": ["in 1", "in 2"], "output": ["out 1", "out 2"]}
        else:
            inputs = {"input": "test input", "output": "test output"}
        batch_results = [STUB_EVAL_RESULT, STUB_EVAL_RESULT]
        async_result = [{"evaluations": [{"eval_id": "queued"}]}]

        with (
            patch(
                "sdk.views.evaluations._run_batched_standalone_eval",
                return_value=batch_results,
            ) as run_batched,
            patch(
                "sdk.views.evaluations._handle_async_eval",
                return_value=async_result,
            ) as handle_async,
        ):
            response = sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": eval_template.name,
                    "inputs": inputs,
                    "is_async": is_async,
                },
                format="json",
            )

        # The response is complete while every send is still held.
        assert response.status_code == status.HTTP_200_OK, response.data
        expected_result = async_result if is_async else [{"evaluations": batch_results}]
        assert response.json() == {"status": True, "result": expected_result}
        assert held_mixpanel.sent == []
        assert handle_async.call_count == int(is_async)
        assert run_batched.call_count == int(batched and not is_async)

        # Each event the branch builds is sent once, with those properties.
        sent = held_mixpanel.drain()
        assert len(held_mixpanel.built) == len(expected_events)
        expected = [
            (names[kind], built)
            for kind, built in zip(expected_events, held_mixpanel.built, strict=True)
        ]
        assert sorted(_without_time(sent), key=lambda e: e[0]) == sorted(
            expected, key=lambda e: e[0]
        )
        for _, props in expected:
            assert props["count"] == (2 if batched else 1)


@pytest.mark.integration
@pytest.mark.api
class TestStandaloneEvalV2UpstreamUnavailable:
    """Gateway busy/down errors return 503 service_unavailable instead of 400."""

    def _post(self, sdk_client, eval_template, inputs=None):
        with patch("sdk.views.evaluations.track_mixpanel_event_in_background"):
            return sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": eval_template.name,
                    "inputs": inputs
                    or {"input": "test input", "output": "test output"},
                    "is_async": False,
                },
                format="json",
            )

    def test_gateway_429_returns_503_with_retry_after_and_no_charge(
        self, sdk_client, eval_template, standalone_billing_unavailable, monkeypatch
    ):
        from structlog.testing import capture_logs

        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )
        from model_hub.models.evaluation import Evaluation
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices
        from tfc.utils.error_codes import get_error_message

        log_row = _processing_row()
        monkeypatch.setattr(
            evaluations,
            "log_and_deduct_cost_for_api_request",
            Mock(return_value=log_row),
        )
        error = UpstreamUnavailableError(
            "RATE_LIMITED: Managed AI rate limit exceeded",
            retry_after=15.2,
        )

        with (
            capture_logs() as logs,
            patch("evaluations.engine.run_eval", side_effect=error),
        ):
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.data
        )
        body = response.json()
        assert body["code"] == "service_unavailable"
        assert body["message"] == get_error_message("PROTECT_UPSTREAM_UNAVAILABLE")
        assert response["Retry-After"] == "16"
        assert "RATE_LIMITED" not in response.content.decode()
        assert log_row.status == APICallStatusChoices.ERROR.value
        assert not Evaluation.objects.filter(eval_template=eval_template).exists()
        assert [
            entry for entry in logs if entry["log_level"] in ("error", "critical")
        ] == []
        assert [
            entry["log_level"]
            for entry in logs
            if entry["event"] == "standalone_eval_upstream_unavailable"
        ] == ["warning"]

    def test_gateway_5xx_returns_503_without_retry_after(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )
        from tfc.utils.error_codes import get_error_message

        error = UpstreamUnavailableError(
            "SERVICE_ERROR: Managed AI service error (504)"
        )

        with patch("evaluations.engine.run_eval", side_effect=error):
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.data
        )
        body = response.json()
        assert body["code"] == "service_unavailable"
        assert body["message"] == get_error_message("PROTECT_UPSTREAM_UNAVAILABLE")
        assert "Retry-After" not in response
        assert "504" not in response.content.decode()

    def test_bad_input_stays_400_without_retry_after(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        response = self._post(
            sdk_client,
            eval_template,
            inputs={"input": "", "output": "test output"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.json()["code"] == "invalid"
        assert "Retry-After" not in response

    @pytest.mark.requires_ee
    def test_unsupported_protect_rule_stays_400(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        from ee.protect.helper import UnsupportedProtectRule

        rule_error = UnsupportedProtectRule(
            "Protect model supports only toxicity, bias_detection, pii, and "
            "prompt_injection evals."
        )

        with patch("evaluations.engine.run_eval", side_effect=rule_error):
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "Protect model supports only" in response.json()["message"]
        assert "Retry-After" not in response

    def test_plan_rate_limit_stays_429(
        self, sdk_client, eval_template, standalone_billing_unavailable, monkeypatch
    ):
        from sdk.utils import evaluations

        rate_limited_row = Mock(status="rate_limited", config="{}")
        monkeypatch.setattr(
            evaluations,
            "log_and_deduct_cost_for_api_request",
            Mock(return_value=rate_limited_row),
        )

        with patch("evaluations.engine.run_eval") as run:
            response = self._post(sdk_client, eval_template)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS, response.data
        assert response.json()["code"] == "rate_limited"
        run.assert_not_called()

    def test_partial_batch_keeps_completed_results_and_omits_retry_after(
        self,
        sdk_client,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )
        from model_hub.models.evaluation import Evaluation
        from sdk.utils import evaluations
        from tfc.constants.api_calls import APICallStatusChoices

        rows = [_processing_row(), _processing_row()]
        monkeypatch.setattr(
            evaluations,
            "log_and_deduct_cost_for_api_request",
            Mock(side_effect=rows),
        )
        gateway_error = UpstreamUnavailableError(
            "RATE_LIMITED: Managed AI rate limit exceeded",
            retry_after=30.0,
        )

        with patch(
            "evaluations.engine.run_eval",
            side_effect=[standalone_eval_result, gateway_error],
        ) as run:
            response = self._post(
                sdk_client,
                eval_template,
                inputs={"input": ["one", "two", "three"], "output": ["a", "b", "c"]},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.data
        )
        body = response.json()
        assert body["code"] == "service_unavailable"
        assert body["failed_index"] == 1
        assert len(body["completed_results"]) == 1
        assert body["completed_results"][0]["reason"] == "Evaluation completed"
        assert "Retry-After" not in response
        assert run.call_count == 2
        assert rows[0].status == APICallStatusChoices.SUCCESS.value
        assert rows[1].status == APICallStatusChoices.ERROR.value
        assert Evaluation.objects.filter(eval_template=eval_template).count() == 1

    def test_first_item_batch_failure_returns_empty_completed_results_and_retry_after(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )

        gateway_error = UpstreamUnavailableError(
            "RATE_LIMITED: Managed AI rate limit exceeded",
            retry_after=20.0,
        )

        with patch("evaluations.engine.run_eval", side_effect=gateway_error) as run:
            response = self._post(
                sdk_client,
                eval_template,
                inputs={"input": ["one", "two"], "output": ["a", "b"]},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.data
        )
        body = response.json()
        assert body["code"] == "service_unavailable"
        assert body["completed_results"] == []
        assert body["failed_index"] == 0
        assert response["Retry-After"] == "20"
        assert run.call_count == 1

    def test_documented_503_response_includes_service_unavailable_and_batch_fields(
        self,
    ):
        from drf_yasg import openapi

        from sdk.serializers.contracts import SDKEvaluationServerErrorResponseSerializer
        from sdk.views.evaluations import StandaloneEvalView_v2

        responses = StandaloneEvalView_v2.post._swagger_auto_schema["responses"]
        response_503 = responses[503]
        assert isinstance(response_503, openapi.Response)
        assert response_503.schema is SDKEvaluationServerErrorResponseSerializer
        for term in (
            "service_unavailable",
            "Retry-After",
            "completed_results",
            "failed_index",
            "idempotency_unavailable",
        ):
            assert term in response_503.description

    def test_oss_without_ee_imports_and_maps_upstream_unavailable(self, monkeypatch):
        import ast
        import importlib.util
        from pathlib import Path

        from agentic_eval.core_evals.fi_utils import exceptions as exceptions_module
        from agentic_eval.core_evals.fi_utils.exceptions import (
            UpstreamUnavailableError,
        )
        from sdk.utils.evaluations import StandaloneEvaluationError
        from sdk.views.evaluations import _standalone_error_response
        from tfc.utils.general_methods import GeneralMethods

        assert exceptions_module.__file__ is not None
        exceptions_path = Path(exceptions_module.__file__)
        tree = ast.parse(exceptions_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "ee" and not alias.name.startswith("ee.")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "ee" and not node.module.startswith("ee.")

        original_import = builtins.__import__

        def without_ee(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "ee" or name.startswith("ee."):
                raise ImportError(f"Blocked enterprise import in OSS test: {name}")
            return original_import(name, globals, locals, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", without_ee)

        spec = importlib.util.spec_from_file_location(
            "_oss_exceptions_probe", exceptions_path
        )
        assert spec is not None and spec.loader is not None
        probe_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe_module)
        assert probe_module.format_retry_after_header(12.3) == "13"

        upstream_response = _standalone_error_response(
            GeneralMethods(),
            StandaloneEvaluationError(
                UpstreamUnavailableError("gateway busy", retry_after=10.0)
            ),
        )
        assert upstream_response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert upstream_response.data["code"] == "service_unavailable"
        assert upstream_response["Retry-After"] == "10"

        bad_response = _standalone_error_response(
            GeneralMethods(),
            StandaloneEvaluationError(ValueError("bad input")),
        )
        assert bad_response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Retry-After" not in bad_response
