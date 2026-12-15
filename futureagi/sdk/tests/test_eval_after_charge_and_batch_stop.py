"""Post-charge failure preservation and stopped-batch reporting for SDK evaluations.

Covers:
  1. Single-call and batched post-charge failures (row save, error-localisation
     trigger, inline trigger, and two sequential post-charge failures) return
     HTTP 200 with the graded answer, one fixed ``skipped_step`` marker, no
     leaked exception text, and no input text in logs.
  2. Pre-charge failures partway through a batch stop with HTTP 500 carrying
     top-level ``completed_results`` and ``failed_index`` (empty list on item 0),
     matching the exact top-level shape of 402, 429, and 400 stops.
  3. Documented OpenAPI responses for 200 and 500 declare the marker and batch
     fields without mutating shared serializers.
"""

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from drf_yasg import openapi
from structlog.testing import capture_logs

from model_hub.models.error_localizer_model import ErrorLocalizerTask
from model_hub.models.evaluation import Evaluation
from sdk.tests import test_evaluations as evaluation_fixtures
from tfc.utils.error_codes import get_error_message
from tfc.utils.evaluation_denials import EvaluationDenied

pytestmark = [pytest.mark.django_db]

api_key = evaluation_fixtures.api_key
eval_template = evaluation_fixtures.eval_template
sdk_client = evaluation_fixtures.sdk_client
standalone_billing_unavailable = evaluation_fixtures.standalone_billing_unavailable

SENSITIVE_INPUT = "sensitive-customer-prompt-9988"


@pytest.fixture
def billing(monkeypatch):
    """Track opened API call log rows and emitted usage events by item input."""
    from sdk.utils import evaluations

    monkeypatch.setitem(
        sys.modules,
        "ee.usage.services.metering",
        SimpleNamespace(
            check_usage=MagicMock(return_value=SimpleNamespace(allowed=True))
        ),
    )
    rows: dict[str, str] = {}

    def open_row(*args, **kwargs):
        log_id = f"row-{len(rows)}"
        rows[log_id] = kwargs["config"]["mappings"]["input"]
        return SimpleNamespace(
            log_id=log_id,
            status="processing",
            config=json.dumps(kwargs["config"]),
            cost=0,
            deducted_cost=0,
            save=MagicMock(),
        )

    charged: list[str] = []
    monkeypatch.setattr(evaluations, "log_and_deduct_cost_for_api_request", open_row)
    monkeypatch.setattr(evaluations, "_emit_jev_usage", lambda *a, **kw: False)
    from ee.usage.services.config import BillingConfig

    real_config = BillingConfig.get()
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        lambda *a, **kw: SimpleNamespace(
            get_eval_per_run_fee=lambda: 0,
            calculate_ai_credits=lambda cost: 1.0,
            # The per-organization API rate limit reads its default from the
            # billing config after authentication (#10957): keep the real one.
            get_entitlement_default=real_config.get_entitlement_default,
        ),
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *a, **kw: charged.append(rows[event.properties["log_id"]]),
    )
    return SimpleNamespace(
        charged=charged,
        opened=lambda: sorted(rows.values()),
        open_row=open_row,
    )


@pytest.fixture
def engine():
    """Grade every input cleanly and record every graded input in order."""
    from evaluations.engine import EvalResult

    graded: list[str] = []

    def run(request):
        item = request.inputs["input"]
        graded.append(item)
        return EvalResult(
            value=1.0,
            data=dict(request.inputs),
            reason=f"graded {item}",
            failure=None,
            runtime=0.1,
            model_used=None,
            metrics=[],
            metadata={},
            output_type="score",
        )

    with patch("evaluations.engine.run_eval", side_effect=run) as mock_run:
        yield SimpleNamespace(graded=graded, mock=mock_run)


def _post(client, template, inputs, *, key=None, **extra):
    batch = isinstance(inputs, list)
    payload = {
        "eval_name": template.name,
        "inputs": {
            "input": inputs,
            "output": ["out"] * len(inputs) if batch else "out",
        },
        "is_async": False,
        **extra,
    }
    headers = {"HTTP_IDEMPOTENCY_KEY": key} if key is not None else {}
    return client.post("/sdk/api/v1/new-eval/", payload, format="json", **headers)


def _entries(response):
    return response.data["result"][0]["evaluations"]


def _assert_no_input_in_logs(logs, needle=SENSITIVE_INPUT):
    for entry in logs:
        assert needle not in json.dumps(entry, default=str)


def test_a_failed_row_save_on_a_single_call_returns_the_answer_not_stored(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-detail-save-1234"
    with (
        capture_logs() as logs,
        patch.object(Evaluation.objects, "create", side_effect=RuntimeError(secret)),
        patch("sdk.utils.evaluations.trigger_inline_eval") as inline_trigger,
    ):
        response = _post(sdk_client, eval_template, SENSITIVE_INPUT)

    assert response.status_code == 200, response.data
    assert secret not in json.dumps(response.data, default=str)
    entries = _entries(response)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["output"] == 1.0
    assert entry["reason"] == f"graded {SENSITIVE_INPUT}"
    assert entry["eval_id"] is None

    from sdk.utils.evaluations import (
        SKIPPED_STEP_KEY,
        SKIPPED_STEP_NOT_STORED,
        SKIPPED_STEP_VALUES,
    )

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_NOT_STORED
    assert entry[SKIPPED_STEP_KEY] in SKIPPED_STEP_VALUES
    assert billing.charged == [SENSITIVE_INPUT]
    inline_trigger.assert_not_called()
    assert Evaluation.objects.count() == 0
    _assert_no_input_in_logs(logs)
    error_logs = [e for e in logs if e.get("log_level") == "error"]
    assert error_logs
    assert any(
        str(eval_template.id) in json.dumps(e, default=str) and "user_id" in e
        for e in error_logs
    )
    for e in error_logs:
        assert eval_template.name not in json.dumps(e, default=str)
        assert "eval_template_name" not in e


def test_a_failed_row_save_in_a_batch_goes_on(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-detail-batch-2345"
    real_create = Evaluation.objects.create
    calls = {"count": 0}

    def fail_on_second(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError(secret)
        return real_create(*args, **kwargs)

    with patch.object(Evaluation.objects, "create", side_effect=fail_on_second):
        response = _post(sdk_client, eval_template, ["one", "two", "three"])

    assert response.status_code == 200, response.data
    assert secret not in json.dumps(response.data, default=str)
    entries = _entries(response)
    assert len(entries) == 3
    assert [e["reason"] for e in entries] == [
        "graded one",
        "graded two",
        "graded three",
    ]

    from sdk.utils.evaluations import (
        SKIPPED_STEP_KEY,
        SKIPPED_STEP_NOT_STORED,
        SKIPPED_STEP_VALUES,
    )

    assert SKIPPED_STEP_KEY not in entries[0]
    assert entries[0]["eval_id"] is not None
    assert entries[1]["eval_id"] is None
    assert entries[1][SKIPPED_STEP_KEY] == SKIPPED_STEP_NOT_STORED
    assert entries[1][SKIPPED_STEP_KEY] in SKIPPED_STEP_VALUES
    assert SKIPPED_STEP_KEY not in entries[2]
    assert entries[2]["eval_id"] is not None
    assert billing.charged == ["one", "two", "three"]
    assert Evaluation.objects.count() == 2


def test_a_failed_inline_trigger_keeps_the_eval_id(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-detail-inline-3456"
    with (
        capture_logs() as logs,
        patch(
            "sdk.utils.evaluations.trigger_inline_eval",
            side_effect=RuntimeError(secret),
        ),
    ):
        response = _post(sdk_client, eval_template, SENSITIVE_INPUT)

    assert response.status_code == 200, response.data
    assert secret not in json.dumps(response.data, default=str)
    entries = _entries(response)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["output"] == 1.0
    assert entry["eval_id"] is not None
    saved = Evaluation.objects.get(id=entry["eval_id"])
    assert saved.id == entry["eval_id"]

    from sdk.utils.evaluations import (
        SKIPPED_STEP_KEY,
        SKIPPED_STEP_NOT_ATTACHED_TO_SPAN,
        SKIPPED_STEP_VALUES,
    )

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_NOT_ATTACHED_TO_SPAN
    assert entry[SKIPPED_STEP_KEY] in SKIPPED_STEP_VALUES
    assert billing.charged == [SENSITIVE_INPUT]
    _assert_no_input_in_logs(logs)
    error_logs = [e for e in logs if e.get("log_level") == "error"]
    assert any(str(saved.id) in json.dumps(e, default=str) for e in error_logs)


def test_a_failed_error_localisation_trigger_keeps_the_eval_id(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-detail-el-4567"
    with (
        capture_logs() as logs,
        patch.object(
            ErrorLocalizerTask.objects,
            "create",
            side_effect=RuntimeError(secret),
        ),
    ):
        response = _post(
            sdk_client, eval_template, SENSITIVE_INPUT, error_localizer=True
        )

    assert response.status_code == 200, response.data
    assert secret not in json.dumps(response.data, default=str)
    entries = _entries(response)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["output"] == 1.0
    assert entry["eval_id"] is not None
    saved = Evaluation.objects.get(id=entry["eval_id"])
    assert saved.error_localizer_id is None
    assert "skipped_step" in entry, entry

    from sdk.utils.evaluations import (
        SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED,
        SKIPPED_STEP_KEY,
        SKIPPED_STEP_VALUES,
    )

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED
    assert entry[SKIPPED_STEP_KEY] in SKIPPED_STEP_VALUES
    assert billing.charged == [SENSITIVE_INPUT]
    _assert_no_input_in_logs(logs)
    assert any(
        str(saved.id) in json.dumps(e, default=str)
        and e.get("log_level") in ("warning", "error")
        for e in logs
    )


def test_a_raising_error_localisation_trigger_keeps_the_eval_id(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-detail-el-raise-4568"
    with (
        capture_logs() as logs,
        patch(
            "sdk.utils.evaluations.trigger_error_localization_for_standalone",
            side_effect=RuntimeError(secret),
        ),
    ):
        response = _post(
            sdk_client, eval_template, SENSITIVE_INPUT, error_localizer=True
        )

    assert response.status_code == 200, response.data
    assert secret not in json.dumps(response.data, default=str)
    entry = _entries(response)[0]
    assert entry["eval_id"] is not None
    saved = Evaluation.objects.get(id=entry["eval_id"])
    assert saved.error_localizer_id is None

    from sdk.utils.evaluations import (
        SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED,
        SKIPPED_STEP_KEY,
        SKIPPED_STEP_VALUES,
    )

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED
    assert entry[SKIPPED_STEP_KEY] in SKIPPED_STEP_VALUES
    assert billing.charged == [SENSITIVE_INPUT]
    _assert_no_input_in_logs(logs)


def test_two_post_charge_failures_keep_first_marker_and_log_both(
    sdk_client, eval_template, billing, engine
):
    secret_el = "secret-detail-two-el-5551"
    secret_inline = "secret-detail-two-inline-5552"
    with (
        capture_logs() as logs,
        patch.object(
            ErrorLocalizerTask.objects,
            "create",
            side_effect=RuntimeError(secret_el),
        ),
        patch(
            "sdk.utils.evaluations.trigger_inline_eval",
            side_effect=RuntimeError(secret_inline),
        ),
    ):
        response = _post(
            sdk_client, eval_template, SENSITIVE_INPUT, error_localizer=True
        )

    assert response.status_code == 200, response.data
    raw = json.dumps(response.data, default=str)
    assert secret_el not in raw
    assert secret_inline not in raw
    entry = _entries(response)[0]
    assert entry["eval_id"] is not None
    saved = Evaluation.objects.get(id=entry["eval_id"])

    from sdk.utils.evaluations import (
        SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED,
        SKIPPED_STEP_KEY,
    )

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED
    assert billing.charged == [SENSITIVE_INPUT]
    _assert_no_input_in_logs(logs)
    id_logs = [
        e
        for e in logs
        if str(saved.id) in json.dumps(e, default=str)
        and e.get("log_level") in ("warning", "error")
    ]
    assert len(id_logs) >= 2


def test_a_log_row_that_cannot_be_opened_stops_the_batch_with_its_results(
    sdk_client, eval_template, billing, engine
):
    calls = {"count": 0}

    def open_then_none(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            return None
        return billing.open_row(*args, **kwargs)

    with patch(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        side_effect=open_then_none,
    ):
        response = _post(sdk_client, eval_template, ["one", "two", "three"])

    assert response.status_code == 500, response.data
    assert response.data["code"] == "server_error"
    assert response.data["message"] == get_error_message(
        "FAILED_TO_RUN_STANDALONE_EVAL"
    )
    assert response.data["failed_index"] == 1
    assert len(response.data["completed_results"]) == 1
    assert response.data["completed_results"][0]["reason"] == "graded one"
    assert billing.charged == ["one"]
    assert engine.graded == ["one"]


@pytest.mark.parametrize("keyed", [False, True], ids=["unkeyed", "keyed-replay"])
def test_insufficient_credits_row_stops_after_the_graded_item(
    sdk_client, eval_template, organization, workspace, billing, engine, keyed
):
    from sdk.utils.eval_idempotency import (
        NEW_EVAL_ROUTE,
        idempotency_cache_key,
        idempotency_key_digest,
    )

    def open_row(**kwargs):
        row = billing.open_row(**kwargs)
        if kwargs["config"]["mappings"]["input"] == "two":
            row.status = "insufficient_credits"
        return row

    key = str(uuid4()) if keyed else None
    inputs = ["one", "two"]
    with patch(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        side_effect=open_row,
    ) as bill:
        response = _post(sdk_client, eval_template, inputs, key=key)
        assert response.status_code == 402, response.data
        body = response.json()
        assert body["code"] == "insufficient_credits"
        assert body["failed_index"] == 1
        assert len(body["completed_results"]) == 1
        entry = body["completed_results"][0]
        assert entry["reason"] == "graded one"
        assert entry["output"] == 1.0
        assert entry["eval_id"] is not None

        if key is not None:
            cache_key = idempotency_cache_key(
                str(organization.id),
                str(workspace.id),
                NEW_EVAL_ROUTE,
                idempotency_key_digest(key),
            )
            stored = cache.get(cache_key)
            assert stored["error"]["kind"] == "batch_error"
            assert stored["error"]["failed_index"] == 1

            replay = _post(sdk_client, eval_template, inputs, key=key)
            assert replay.status_code == 402, replay.data
            replay_body = replay.json()
            assert replay_body["code"] == body["code"]
            assert replay_body["failed_index"] == body["failed_index"]
            assert replay_body["completed_results"] == body["completed_results"]

    assert bill.call_count == 2
    assert engine.graded == ["one"]
    assert billing.charged == ["one"]


def test_a_database_down_after_item_one(sdk_client, eval_template, billing, engine):
    calls = {"count": 0}

    def open_then_none(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            return None
        return billing.open_row(*args, **kwargs)

    with (
        patch.object(
            Evaluation.objects,
            "create",
            side_effect=RuntimeError("database-down-after-grade"),
        ),
        patch(
            "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
            side_effect=open_then_none,
        ),
    ):
        response = _post(sdk_client, eval_template, ["one", "two"])

    assert response.status_code == 500, response.data
    assert "database-down-after-grade" not in json.dumps(response.data, default=str)
    assert response.data["failed_index"] == 1
    assert len(response.data["completed_results"]) == 1
    item_one = response.data["completed_results"][0]
    assert item_one["reason"] == "graded one"
    assert item_one["eval_id"] is None

    from sdk.utils.evaluations import SKIPPED_STEP_KEY, SKIPPED_STEP_NOT_STORED

    assert item_one[SKIPPED_STEP_KEY] == SKIPPED_STEP_NOT_STORED
    assert billing.charged == ["one"]
    assert engine.graded == ["one"]


def test_a_first_item_failure_before_the_charge_returns_an_empty_list(
    sdk_client, eval_template, billing, engine
):
    with patch(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        return_value=None,
    ):
        response = _post(sdk_client, eval_template, ["one", "two"])

    assert response.status_code == 500, response.data
    assert response.data["code"] == "server_error"
    assert response.data["completed_results"] == []
    assert response.data["failed_index"] == 0
    assert billing.charged == []
    assert engine.graded == []


def test_a_stop_body_never_carries_the_exception_text(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-ledger-exception-8899"
    with patch(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        side_effect=RuntimeError(secret),
    ):
        response = _post(sdk_client, eval_template, "one")

    assert response.status_code == 500, response.data
    assert secret not in json.dumps(response.data, default=str)
    assert "completed_results" not in response.data
    assert billing.charged == []
    assert engine.graded == []


def test_one_shape_for_every_stop(
    sdk_client, eval_template, billing, engine, monkeypatch
):
    # 1) 402 billing/usage denial on item 2
    class _OSSPaymentDenied(EvaluationDenied):
        code = "FREE_TIER_LIMIT"

        def __init__(self, check_result):
            super().__init__(
                getattr(check_result, "reason", "Free tier limit reached"),
                code=getattr(check_result, "error_code", "FREE_TIER_LIMIT"),
            )

        def _response(self, general_methods):
            return general_methods.custom_error_response(402, str(self), code=self.code)

    try:
        from ee.usage.exceptions import UsageLimitExceeded  # noqa: F401
    except ImportError:
        monkeypatch.setitem(
            sys.modules,
            "ee.usage.exceptions",
            SimpleNamespace(UsageLimitExceeded=_OSSPaymentDenied),
        )

    check_calls = {"n": 0}

    def allow_then_deny(*args, **kwargs):
        check_calls["n"] += 1
        if check_calls["n"] == 2:
            return SimpleNamespace(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                reason="Free tier limit reached",
                dimension="evaluations",
                current_usage=1,
                limit=1,
                upgrade_cta=None,
            )
        return SimpleNamespace(allowed=True)

    monkeypatch.setitem(
        sys.modules,
        "ee.usage.services.metering",
        SimpleNamespace(check_usage=allow_then_deny),
    )
    resp_402 = _post(sdk_client, eval_template, ["one", "two"])
    assert resp_402.status_code == 402, resp_402.data

    # Restore allowed metering for the remaining stops.
    monkeypatch.setitem(
        sys.modules,
        "ee.usage.services.metering",
        SimpleNamespace(
            check_usage=MagicMock(return_value=SimpleNamespace(allowed=True))
        ),
    )

    # 2) 429 rate-limit denial on item 2
    rl_calls = {"n": 0}

    def open_then_rate_limited(*args, **kwargs):
        rl_calls["n"] += 1
        if rl_calls["n"] == 2:
            return SimpleNamespace(
                log_id="row-rl",
                status="rate_limited",
                config="{}",
                cost=0,
                deducted_cost=0,
                save=MagicMock(),
            )
        return billing.open_row(*args, **kwargs)

    with patch(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        side_effect=open_then_rate_limited,
    ):
        resp_429 = _post(sdk_client, eval_template, ["one", "two"])
    assert resp_429.status_code == 429, resp_429.data

    # 3) 400 grading failure on item 2
    from evaluations.engine import EvalResult

    def grade_then_fail(request):
        item = request.inputs["input"]
        if item == "two":
            raise RuntimeError("engine grading failed")
        return EvalResult(
            value=1.0,
            data=dict(request.inputs),
            reason=f"graded {item}",
            failure=None,
            runtime=0.1,
            model_used=None,
            metrics=[],
            metadata={},
            output_type="score",
        )

    with patch("evaluations.engine.run_eval", side_effect=grade_then_fail):
        resp_400 = _post(sdk_client, eval_template, ["one", "two"])
    assert resp_400.status_code == 400, resp_400.data

    # 4) 500 pre-charge failure on item 2
    err_calls = {"n": 0}

    def open_then_none(*args, **kwargs):
        err_calls["n"] += 1
        if err_calls["n"] == 2:
            return None
        return billing.open_row(*args, **kwargs)

    with patch(
        "sdk.utils.evaluations.log_and_deduct_cost_for_api_request",
        side_effect=open_then_none,
    ):
        resp_500 = _post(sdk_client, eval_template, ["one", "two"])
    assert resp_500.status_code == 500, resp_500.data

    for resp in (resp_402, resp_429, resp_400, resp_500):
        assert "completed_results" in resp.data, (resp.status_code, resp.data)
        assert "failed_index" in resp.data, (resp.status_code, resp.data)
        assert resp.data["failed_index"] == 1
        assert len(resp.data["completed_results"]) == 1
        assert resp.data["completed_results"][0]["reason"] == "graded one"


def test_the_documented_responses_name_the_marker_and_the_batch_fields():
    from sdk.serializers.contracts import (
        SDKErrorResponseSerializer,
        SDKStandaloneEvalResponseSerializer,
    )
    from sdk.views.evaluations import StandaloneEvalView_v2

    responses = StandaloneEvalView_v2.post._swagger_auto_schema["responses"]
    resp_200 = responses[200]
    assert isinstance(resp_200, openapi.Response)
    assert resp_200.schema is SDKStandaloneEvalResponseSerializer
    assert "skipped_step" in resp_200.description

    from sdk.utils.evaluations import SKIPPED_STEP_KEY, SKIPPED_STEP_VALUES

    assert SKIPPED_STEP_KEY in resp_200.description
    for value in SKIPPED_STEP_VALUES:
        assert value in resp_200.description

    resp_500 = responses[500]
    assert isinstance(resp_500, openapi.Response), resp_500
    assert "completed_results" in resp_500.description
    assert "failed_index" in resp_500.description

    from sdk.serializers.contracts import SDKEvaluationServerErrorResponseSerializer

    assert resp_500.schema is SDKEvaluationServerErrorResponseSerializer
    assert resp_500.schema is not SDKErrorResponseSerializer

    # Shared SDKErrorResponseSerializer remains untouched for other views.
    shared_fields = SDKErrorResponseSerializer().fields
    assert "completed_results" not in shared_fields
    assert "failed_index" not in shared_fields

    # Dedicated 500 serializer declares and validates both batch fields.
    fields = SDKEvaluationServerErrorResponseSerializer().fields
    assert "completed_results" in fields
    assert "failed_index" in fields

    payload = {
        "status": False,
        "code": "server_error",
        "message": get_error_message("FAILED_TO_RUN_STANDALONE_EVAL"),
        "result": get_error_message("FAILED_TO_RUN_STANDALONE_EVAL"),
        "completed_results": [
            {
                "name": "Test Eval Template",
                "reason": "graded one",
                "runtime": 0.1,
                "output": 1.0,
                "output_type": "score",
                "eval_id": None,
                SKIPPED_STEP_KEY: SKIPPED_STEP_VALUES[0],
            }
        ],
        "failed_index": 1,
    }
    serializer = SDKEvaluationServerErrorResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert (
        serializer.validated_data["completed_results"] == payload["completed_results"]
    )
    assert serializer.validated_data["failed_index"] == 1


def test_post_charge_save_failure_works_without_enterprise_billing(
    sdk_client, eval_template, standalone_billing_unavailable, engine
):
    with patch.object(
        Evaluation.objects, "create", side_effect=RuntimeError("oss-db-down")
    ):
        response = _post(sdk_client, eval_template, "oss-item")

    assert response.status_code == 200, response.data
    assert "oss-db-down" not in json.dumps(response.data, default=str)
    entry = _entries(response)[0]
    assert entry["output"] == 1.0
    assert entry["eval_id"] is None

    from sdk.utils.evaluations import SKIPPED_STEP_KEY, SKIPPED_STEP_NOT_STORED

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_NOT_STORED


def test_error_localisation_succeeding_links_row_without_marker(
    sdk_client, eval_template, billing, engine
):
    from sdk.utils.evaluations import SKIPPED_STEP_KEY

    single_resp = _post(sdk_client, eval_template, "single-el", error_localizer=True)
    assert single_resp.status_code == 200, single_resp.data
    single_entry = _entries(single_resp)[0]
    assert SKIPPED_STEP_KEY not in single_entry
    assert single_entry["eval_id"] is not None
    single_row = Evaluation.objects.get(id=single_entry["eval_id"])
    assert single_row.error_localizer_id is not None
    assert ErrorLocalizerTask.objects.filter(id=single_row.error_localizer_id).exists()

    batch_resp = _post(
        sdk_client, eval_template, ["batch-a", "batch-b"], error_localizer=True
    )
    assert batch_resp.status_code == 200, batch_resp.data
    batch_entries = _entries(batch_resp)
    assert len(batch_entries) == 2
    for entry in batch_entries:
        assert SKIPPED_STEP_KEY not in entry
        assert entry["eval_id"] is not None
        row = Evaluation.objects.get(id=entry["eval_id"])
        assert row.error_localizer_id is not None
        assert ErrorLocalizerTask.objects.filter(id=row.error_localizer_id).exists()


def test_a_failed_error_localisation_link_save_keeps_eval_id_and_sets_marker(
    sdk_client, eval_template, billing, engine
):
    secret = "secret-detail-link-save-7777"
    real_save = Evaluation.save

    def fail_link_save(self, *args, **kwargs):
        if not kwargs.get("force_insert") and self.error_localizer_id is not None:
            raise RuntimeError(secret)
        return real_save(self, *args, **kwargs)

    with (
        capture_logs() as logs,
        patch.object(Evaluation, "save", autospec=True, side_effect=fail_link_save),
    ):
        response = _post(
            sdk_client, eval_template, SENSITIVE_INPUT, error_localizer=True
        )

    assert response.status_code == 200, response.data
    assert secret not in json.dumps(response.data, default=str)
    entry = _entries(response)[0]
    assert entry["output"] == 1.0
    assert entry["eval_id"] is not None
    saved = Evaluation.objects.get(id=entry["eval_id"])
    assert saved.error_localizer_id is None

    from sdk.utils.evaluations import (
        SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED,
        SKIPPED_STEP_KEY,
        SKIPPED_STEP_VALUES,
    )

    assert entry[SKIPPED_STEP_KEY] == SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED
    assert entry[SKIPPED_STEP_KEY] in SKIPPED_STEP_VALUES
    assert billing.charged == [SENSITIVE_INPUT]
    _assert_no_input_in_logs(logs)
    error_logs = [e for e in logs if e.get("log_level") == "error"]
    assert any(str(saved.id) in json.dumps(e, default=str) for e in error_logs)
