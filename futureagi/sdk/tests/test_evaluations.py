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
            "output": {"output": None, "reason": str(engine_error)},
        }
        log_row.save.assert_called_once_with()
        assert str(raised.value) == str(engine_error)
        assert raised.value.args == (engine_error,)
        assert raised.value.__context__ is engine_error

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

    def test_new_eval_engine_error_without_billing_returns_original_error(
        self, sdk_client, eval_template, standalone_billing_unavailable
    ):
        from model_hub.models.evaluation import Evaluation

        engine_error = RuntimeError("Evaluation engine failed")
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
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert response.json() == {
            "status": False,
            "type": "validation_error",
            "code": "invalid",
            "detail": str(engine_error),
            "message": str(engine_error),
            "error": str(engine_error),
            "result": str(engine_error),
        }
        assert "ee.usage.services.metering" in standalone_billing_unavailable
        assert not Evaluation.objects.filter(eval_template=eval_template).exists()

    def test_new_eval_post_async_persists_function_params(
        self, auth_client, function_param_eval_template
    ):
        from model_hub.models.evaluation import Evaluation

        with patch("tfc.temporal.evaluations.start_evaluation_workflow") as mock_start:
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


@pytest.mark.integration
@pytest.mark.api
class TestConfigureEvaluationsAPI:
    """Tests for /sdk/api/v1/configure-evaluations/ endpoint."""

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
        self, sdk_client, held_mixpanel
    ):
        from analytics.utils import MixpanelEvents

        with patch("sdk.views.evaluations._run_protect", return_value=STUB_EVAL_RESULT):
            response = sdk_client.post(
                "/sdk/api/v1/eval/",
                {"inputs": [{"input": "hello"}], "config": {"7": {}}},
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
        assert started["eval_id"] == completed["eval_id"] == 7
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


def _organization_template(organization, workspace):
    """A custom template saved in ``organization``'s ``workspace``."""
    import uuid

    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate

    return EvalTemplate.no_workspace_objects.create(
        name=f"request-organization-eval-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Judge {{output}}",
            "output": "Pass/Fail",
            "required_keys": ["output"],
            "custom_eval": True,
        },
    )


def _engine_checking_the_owner(seen, result):
    """Stands in for run_eval: records the request, applies the engine's owner check."""
    from evaluations.engine.instance import refuse_foreign_template

    def engine(request):
        seen.append(request)
        refuse_foreign_template(request.eval_template, request.organization_id)
        return result

    return engine


def _billing_log(monkeypatch):
    """Stands in for the usage log: records each call, returns a fresh
    processing row for it."""
    from sdk.utils import evaluations
    from tfc.constants.api_calls import APICallStatusChoices

    def log_row(**kwargs):
        return Mock(
            status=APICallStatusChoices.PROCESSING.value,
            config=json.dumps({"source": "standalone_v2"}),
        )

    bill = Mock(side_effect=log_row)
    monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", bill)
    return bill


@pytest.mark.integration
class TestStandaloneEvalRunsInTheRequestOrganization:
    """The eval runs, bills and is checked in the request's organization (an
    API key's own), the one its template was found in, not the user's home
    organization."""

    def test_the_api_keys_own_template_runs_when_the_users_home_is_elsewhere(
        self,
        sdk_client,
        user,
        organization,
        workspace,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from accounts.models import Organization, User
        from model_hub.models.evaluation import Evaluation

        home = Organization.objects.create(name="Home Organization")
        User.objects.filter(pk=user.pk).update(organization=home)
        template = _organization_template(organization, workspace)
        seen = []

        with (
            patch(
                "evaluations.engine.run_eval",
                side_effect=_engine_checking_the_owner(seen, standalone_eval_result),
            ),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
            patch("sdk.utils.evaluations.trigger_inline_eval"),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": template.name,
                    "inputs": {"output": "test output"},
                    "is_async": False,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        (request,) = seen
        assert request.organization_id == str(organization.id)
        evaluation = Evaluation.objects.get(eval_template=template)
        assert evaluation.organization_id == organization.id

    def test_the_request_organization_wins_over_the_users_home(
        self,
        user,
        organization,
        workspace,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from accounts.models import Organization, User
        from sdk.utils import evaluations

        home = Organization.objects.create(name="Home Organization")
        User.objects.filter(pk=user.pk).update(organization=home)
        user.refresh_from_db()
        template = _organization_template(organization, workspace)
        inputs = {"output": "test output"}

        seen = []
        with patch(
            "evaluations.engine.run_eval",
            side_effect=_engine_checking_the_owner(seen, standalone_eval_result),
        ):
            evaluations._run_eval(
                template, inputs, None, user, workspace, organization=organization
            )
        assert seen[0].organization_id == str(organization.id)

        # Without the request's organization the home one is used, and the
        # template of another organization is refused there.
        with (
            patch(
                "evaluations.engine.run_eval",
                side_effect=_engine_checking_the_owner([], standalone_eval_result),
            ),
            pytest.raises(
                evaluations.StandaloneEvaluationError,
                match="not available to this organization",
            ),
        ):
            evaluations._run_eval(template, inputs, None, user, workspace)

    def test_a_batched_eval_runs_and_bills_in_the_request_organization(
        self,
        sdk_client,
        user,
        organization,
        workspace,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from accounts.models import Organization, User
        from model_hub.models.evaluation import Evaluation

        home = Organization.objects.create(name="Home Organization")
        User.objects.filter(pk=user.pk).update(organization=home)
        template = _organization_template(organization, workspace)
        bill = _billing_log(monkeypatch)
        seen = []

        with (
            patch(
                "evaluations.engine.run_eval",
                side_effect=_engine_checking_the_owner(seen, standalone_eval_result),
            ),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
            patch("sdk.utils.evaluations.trigger_inline_eval"),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/new-eval/",
                {
                    "eval_name": template.name,
                    "inputs": {"output": ["first output", "second output"]},
                    "is_async": False,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert len(seen) == 2
        assert all(r.organization_id == str(organization.id) for r in seen)
        assert bill.call_count == 2
        assert all(
            call.kwargs["organization"] == organization for call in bill.call_args_list
        )
        rows = Evaluation.objects.filter(eval_template=template)
        assert rows.count() == 2
        assert {row.organization_id for row in rows} == {organization.id}

    def test_a_v1_protect_eval_runs_and_bills_in_the_request_organization(
        self,
        sdk_client,
        user,
        organization,
        workspace,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from accounts.models import Organization, User

        home = Organization.objects.create(name="Home Organization")
        User.objects.filter(pk=user.pk).update(organization=home)
        template = _organization_template(organization, workspace)
        template.eval_id = 999104
        template.save(update_fields=["eval_id"])
        bill = _billing_log(monkeypatch)
        seen = []

        with (
            patch(
                "evaluations.engine.run_eval",
                side_effect=_engine_checking_the_owner(seen, standalone_eval_result),
            ),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = sdk_client.post(
                "/sdk/api/v1/eval/",
                {
                    "inputs": [{"input": "hello"}],
                    "config": {str(template.eval_id): {}},
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        (request,) = seen
        assert request.eval_template.id == template.id
        assert request.organization_id == str(organization.id)
        bill.assert_called_once()
        assert bill.call_args.kwargs["organization"] == organization

    def test_an_async_eval_runs_in_the_evaluations_organization(
        self,
        user,
        organization,
        workspace,
        standalone_billing_unavailable,
        standalone_eval_result,
        monkeypatch,
    ):
        from accounts.models import Organization, User
        from model_hub.models.evaluation import Evaluation, StatusChoices
        from tfc.temporal.evaluations.activities import _run_single_evaluation_sync

        home = Organization.objects.create(name="Home Organization")
        User.objects.filter(pk=user.pk).update(organization=home)
        user.refresh_from_db()
        template = _organization_template(organization, workspace)
        evaluation = Evaluation.objects.create(
            user=user,
            organization=organization,
            workspace=workspace,
            eval_template=template,
            input_data={"output": "test output"},
            eval_config={},
        )
        assert evaluation.organization_id != user.organization_id
        bill = _billing_log(monkeypatch)
        seen = []

        with (
            patch("tfc.temporal.evaluations.activities.close_old_connections"),
            patch(
                "evaluations.engine.run_eval",
                side_effect=_engine_checking_the_owner(seen, standalone_eval_result),
            ),
            patch("tracer.utils.inline_evals.trigger_inline_eval"),
        ):
            result = _run_single_evaluation_sync(str(evaluation.id))

        assert result["status"] == StatusChoices.COMPLETED, result
        (request,) = seen
        assert request.organization_id == str(organization.id)
        bill.assert_called_once()
        assert bill.call_args.kwargs["organization"] == organization
        evaluation.refresh_from_db()
        assert evaluation.status == StatusChoices.COMPLETED
        assert evaluation.organization_id == organization.id


@pytest.mark.integration
class TestStandaloneEvalKnowledgeBase:
    """A knowledge base named by a standalone eval must be one of the request's
    organization and workspace; any other is refused before anything runs."""

    INPUTS = {"input": "test input", "output": "test output"}

    @pytest.mark.parametrize(
        "where",
        [
            pytest.param("top", id="kb_id"),
            pytest.param("params", id="params.knowledge_base_id"),
        ],
    )
    def test_another_organizations_knowledge_base_is_refused(
        self,
        user,
        organization,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        where,
    ):
        from accounts.models import Organization
        from model_hub.models.develop_dataset import KnowledgeBaseFile
        from sdk.utils import evaluations

        other = Organization.objects.create(name="Other Knowledge Base Organization")
        foreign_kb = KnowledgeBaseFile.no_workspace_objects.create(
            name="Other organization's knowledge base",
            organization=other,
            workspace=None,
            created_by="Other User",
        )
        if where == "top":
            eval_config = {"kb_id": str(foreign_kb.id)}
        else:
            eval_config = {"params": {"knowledge_base_id": str(foreign_kb.id)}}

        with (
            patch("evaluations.engine.run_eval") as run,
            pytest.raises(
                evaluations.StandaloneEvaluationError,
                match="Knowledge base not found",
            ),
        ):
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                workspace,
                eval_config=eval_config,
                organization=organization,
            )
        run.assert_not_called()

    def test_a_malformed_knowledge_base_id_is_refused(
        self,
        user,
        organization,
        workspace,
        eval_template,
        standalone_billing_unavailable,
    ):
        from sdk.utils import evaluations

        with (
            patch("evaluations.engine.run_eval") as run,
            pytest.raises(
                evaluations.StandaloneEvaluationError,
                match="Knowledge base not found",
            ),
        ):
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                workspace,
                eval_config={"kb_id": "not-a-knowledge-base"},
                organization=organization,
            )
        run.assert_not_called()

    def test_the_request_organizations_knowledge_base_is_used(
        self,
        user,
        organization,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from model_hub.models.develop_dataset import KnowledgeBaseFile
        from sdk.utils import evaluations

        own_kb = KnowledgeBaseFile.no_workspace_objects.create(
            name="Own knowledge base",
            organization=organization,
            workspace=workspace,
            created_by="Test User",
        )

        with patch(
            "evaluations.engine.run_eval", return_value=standalone_eval_result
        ) as run:
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                workspace,
                eval_config={"kb_id": str(own_kb.id)},
                organization=organization,
            )

        run.assert_called_once()
        assert str(run.call_args.args[0].kb_id) == str(own_kb.id)

    @pytest.mark.parametrize(
        "where",
        [
            pytest.param("top", id="kb_id"),
            pytest.param("params", id="params.knowledge_base_id"),
        ],
    )
    def test_another_workspaces_knowledge_base_is_refused(
        self,
        user,
        organization,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        where,
    ):
        from sdk.utils import evaluations

        other_workspace = _non_default_workspace(organization, user)
        other_kb = _workspace_knowledge_base(organization, other_workspace)
        if where == "top":
            eval_config = {"kb_id": str(other_kb.id)}
        else:
            eval_config = {"params": {"knowledge_base_id": str(other_kb.id)}}

        with (
            patch("evaluations.engine.run_eval") as run,
            pytest.raises(
                evaluations.StandaloneEvaluationError,
                match="Knowledge base not found",
            ),
        ):
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                workspace,
                eval_config=eval_config,
                organization=organization,
            )
        run.assert_not_called()

    def test_a_knowledge_base_in_the_callers_own_workspace_is_used(
        self,
        user,
        organization,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from sdk.utils import evaluations

        own_workspace = _non_default_workspace(organization, user)
        own_kb = _workspace_knowledge_base(organization, own_workspace)

        with patch(
            "evaluations.engine.run_eval", return_value=standalone_eval_result
        ) as run:
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                own_workspace,
                eval_config={"kb_id": str(own_kb.id)},
                organization=organization,
            )

        run.assert_called_once()
        assert str(run.call_args.args[0].kb_id) == str(own_kb.id)

    def test_without_a_workspace_any_of_the_organizations_knowledge_bases_is_used(
        self,
        user,
        organization,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from sdk.utils import evaluations

        other_workspace = _non_default_workspace(organization, user)
        kb = _workspace_knowledge_base(organization, other_workspace)

        with patch(
            "evaluations.engine.run_eval", return_value=standalone_eval_result
        ) as run:
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                None,
                eval_config={"kb_id": str(kb.id)},
                organization=organization,
            )

        run.assert_called_once()
        assert str(run.call_args.args[0].kb_id) == str(kb.id)

    @pytest.mark.parametrize(
        "named_in",
        [
            pytest.param(
                lambda kb: {"knowledge_bases": [kb]},
                id="knowledge_bases",
            ),
            pytest.param(
                lambda kb: {"params": {"knowledge_bases": [kb]}},
                id="params.knowledge_bases",
            ),
            pytest.param(
                lambda kb: {"run_config": {"knowledge_base_id": kb}},
                id="run_config.knowledge_base_id",
            ),
            pytest.param(
                lambda kb: {"run_config": {"knowledge_bases": [kb]}},
                id="run_config.knowledge_bases",
            ),
            pytest.param(
                lambda kb: {"params": {"run_config": {"knowledge_base_id": kb}}},
                id="params.run_config.knowledge_base_id",
            ),
            pytest.param(
                lambda kb: {"params": {"run_config": {"knowledge_bases": [kb]}}},
                id="params.run_config.knowledge_bases",
            ),
            pytest.param(
                lambda kb: {"params": {"knowledge_bases": {kb: True}}},
                id="params.knowledge_bases-dict",
            ),
            pytest.param(
                lambda kb: {"run_config": {"knowledge_bases": kb}},
                id="run_config.knowledge_bases-str",
            ),
        ],
    )
    def test_another_organizations_knowledge_base_is_refused_in_every_spelling(
        self,
        user,
        organization,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        named_in,
    ):
        from accounts.models import Organization
        from model_hub.models.develop_dataset import KnowledgeBaseFile
        from sdk.utils import evaluations

        other = Organization.objects.create(name="Other Knowledge Base Organization")
        foreign_kb = KnowledgeBaseFile.no_workspace_objects.create(
            name="Other organization's knowledge base",
            organization=other,
            workspace=None,
            created_by="Other User",
        )
        # Only this one spelling names a knowledge base: no kb_id and no
        # knowledge_base_id, so the refusal comes from this spelling alone.
        eval_config = named_in(str(foreign_kb.id))

        with (
            patch("evaluations.engine.run_eval") as run,
            pytest.raises(
                evaluations.StandaloneEvaluationError,
                match="Knowledge base not found",
            ),
        ):
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                workspace,
                eval_config=eval_config,
                organization=organization,
            )
        run.assert_not_called()

    def test_the_request_organizations_knowledge_bases_lists_are_used(
        self,
        user,
        organization,
        workspace,
        eval_template,
        standalone_billing_unavailable,
        standalone_eval_result,
    ):
        from model_hub.models.develop_dataset import KnowledgeBaseFile
        from sdk.utils import evaluations

        own_kb = KnowledgeBaseFile.no_workspace_objects.create(
            name="Own knowledge base",
            organization=organization,
            workspace=workspace,
            created_by="Test User",
        )
        own_id = str(own_kb.id)
        eval_config = {
            "run_config": {"knowledge_bases": [own_id]},
            "params": {"knowledge_bases": [own_id]},
        }

        with (
            patch(
                "sdk.utils.evaluations._resolve_knowledge_base_id",
                wraps=evaluations._resolve_knowledge_base_id,
            ) as resolve,
            patch(
                "evaluations.engine.run_eval", return_value=standalone_eval_result
            ) as run,
        ):
            evaluations._run_eval(
                eval_template,
                self.INPUTS,
                None,
                user,
                workspace,
                eval_config=eval_config,
                organization=organization,
            )

        # Both spellings were checked against the request's organization and
        # workspace, and the engine still ran with them.
        assert [call.args for call in resolve.call_args_list] == [
            (own_id, organization, workspace),
            (own_id, organization, workspace),
        ]
        run.assert_called_once()
        runtime_config = run.call_args.args[0].runtime_config
        assert runtime_config["knowledge_bases"] == [own_id]
        assert runtime_config["run_config"]["knowledge_bases"] == [own_id]


def _non_default_workspace(organization, user):
    """A second, non-default workspace of ``organization``."""
    import uuid

    from accounts.models import Workspace

    return Workspace.objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _workspace_knowledge_base(organization, workspace):
    """A knowledge base saved in ``organization``'s ``workspace``."""
    from model_hub.models.develop_dataset import KnowledgeBaseFile

    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Workspace knowledge base",
        organization=organization,
        workspace=workspace,
        created_by="Test User",
    )
    assert kb.workspace_id == workspace.id
    return kb
