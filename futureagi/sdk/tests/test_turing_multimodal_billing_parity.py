"""Unit tests verifying routed Turing audio/PDF billing & usage parity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from sdk.utils.helpers import (
    _get_api_call_type,
    _get_billing_event_type,
    _promote_routed_turing_api_call_type,
)


@pytest.mark.parametrize("model", ["turing_flash", "turing_small"])
@pytest.mark.parametrize(
    ("mappings", "runtime_config"),
    [
        ({"input": "https://storage.example/recordings/call.wav?sig=1"}, None),
        ({"input": "data:audio/mp3;base64,SUQzAw=="}, None),
        ({"doc": "https://storage.example/files/spec.pdf"}, None),
        ({"doc": "data:application/pdf;base64,JVBERi0xLjQ="}, None),
        (
            {"input": "https://cdn.example/no-ext"},
            {"input_data_types": {"input": "audio"}},
        ),
        (
            {"doc": "https://cdn.example/no-ext"},
            {"input_data_types": {"doc": "pdf"}},
        ),
        ({"raw": b"%PDF-1.7\n"}, None),
        ({"raw": b"RIFF\x00\x00\x00\x00WAVEfmt "}, None),
    ],
)
def test_get_api_call_type_promotes_flash_and_small_to_large_for_audio_and_pdf(
    model, mappings, runtime_config
):
    call_type = _get_api_call_type(
        model,
        runtime_config=runtime_config,
        mappings=mappings,
    )
    assert call_type == "turing_large_evaluator"


@pytest.mark.parametrize(
    ("model", "mappings", "runtime_config", "inputs_as_text", "expected"),
    [
        (
            "turing_flash",
            {"input": "plain text"},
            None,
            False,
            "turing_flash_evaluator",
        ),
        (
            "turing_small",
            {"img": "https://cdn.example/photo.png"},
            None,
            False,
            "turing_small_evaluator",
        ),
        (
            "turing_flash",
            {"video": "https://cdn.example/clip.webm"},
            None,
            False,
            "turing_flash_evaluator",
        ),
        (
            "turing_flash",
            {"input": "https://cdn.example/call.wav"},
            None,
            True,
            "turing_flash_evaluator",
        ),
        (
            "turing_small",
            {"input": "https://cdn.example/call.wav"},
            {"inputs_as_text": True},
            False,
            "turing_small_evaluator",
        ),
    ],
)
def test_get_api_call_type_keeps_flash_or_small_when_not_routed(
    model, mappings, runtime_config, inputs_as_text, expected
):
    call_type = _get_api_call_type(
        model,
        runtime_config=runtime_config,
        mappings=mappings,
        inputs_as_text=inputs_as_text,
    )
    assert call_type == expected


@pytest.mark.parametrize(
    "base_type", ["turing_flash_evaluator", "turing_small_evaluator"]
)
@pytest.mark.parametrize("effective_model", ["turing_large", "turing_large_xl"])
def test_get_billing_event_type_promotes_when_evaluator_routed_to_large(
    base_type, effective_model
):
    evaluator = SimpleNamespace(_effective_model=effective_model)
    assert (
        _get_billing_event_type(base_type, "turing_flash", evaluator=evaluator)
        == "turing_large_evaluator"
    )
    assert (
        _promote_routed_turing_api_call_type(base_type, evaluator=evaluator)
        == "turing_large_evaluator"
    )


def test_get_billing_event_type_keeps_flash_when_not_routed():
    evaluator = SimpleNamespace(_effective_model="turing_flash")
    assert (
        _get_billing_event_type(
            "turing_flash_evaluator", "turing_flash", evaluator=evaluator
        )
        == "turing_flash_evaluator"
    )


@pytest.mark.requires_ee
def test_usage_entries_promotes_extensionless_audio_and_pdf_and_respects_text_flag():
    usage_entries = pytest.importorskip("ee.usage.utils.usage_entries")

    assert (
        usage_entries._resolve_api_call_type_for_modalities(
            "turing_flash_evaluator", {"audio"}, {"mappings": {}}
        )
        == "turing_large_evaluator"
    )
    assert (
        usage_entries._resolve_api_call_type_for_modalities(
            "turing_small_evaluator", {"pdf"}, {"mappings": {}}
        )
        == "turing_large_evaluator"
    )
    assert (
        usage_entries._resolve_api_call_type_for_modalities(
            "turing_flash_evaluator",
            {"audio"},
            {"mappings": {}, "inputs_as_text": True},
        )
        == "turing_flash_evaluator"
    )


@pytest.mark.requires_ee
def test_dataset_runner_handle_api_call_enforces_large_quota_and_logs_large():
    pytest.importorskip("ee.usage.services.metering")
    from model_hub.views.eval_runner import EvaluationRunner

    run = EvaluationRunner.__new__(EvaluationRunner)
    run.user_eval_metric_id = "metric-1"
    run.user_eval_metric = SimpleNamespace(
        id="metric-1",
        model="turing_flash",
        config={},
        template=SimpleNamespace(id="template-1", eval_type="llm", config={}),
        organization=SimpleNamespace(id="org-1"),
    )
    run.eval_template = run.user_eval_metric.template
    run.futureagi_eval = False
    run.source_configs = None
    run._resolved_version = None
    run.source = "dataset"
    run.source_id = "dataset-1"

    checked: list[tuple[str, str]] = []

    def _allow_check(org_id, event_type, amount=0):
        checked.append((org_id, event_type))
        return SimpleNamespace(allowed=True, reason="")

    with (
        patch(
            "model_hub.views.eval_runner.read_evaluation_workspace", return_value=None
        ),
        patch.object(EvaluationRunner, "_get_input_token_count", return_value=1),
        patch.object(EvaluationRunner, "_prepare_mapping_data", return_value=([], {})),
        patch.object(
            EvaluationRunner,
            "map_fields",
            return_value={"recording": "https://cdn.example/call.wav"},
        ),
        patch("ee.usage.services.metering.check_usage", side_effect=_allow_check),
        patch(
            "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(status="processing"),
        ) as logged,
    ):
        run._handle_api_call(SimpleNamespace(id="row-1"), {}, {})

    assert checked == [("org-1", "turing_large_evaluator")]
    assert logged.call_args.args[1] == "turing_large_evaluator"


@pytest.mark.requires_ee
def test_dataset_runner_handle_api_call_blocks_when_routed_large_quota_exceeded():
    pytest.importorskip("ee.usage.services.metering")
    from model_hub.views.eval_runner import EvaluationRunner

    run = EvaluationRunner.__new__(EvaluationRunner)
    run.user_eval_metric_id = "metric-1"
    run.user_eval_metric = SimpleNamespace(
        id="metric-1",
        model="turing_flash",
        config={},
        template=SimpleNamespace(id="template-1", eval_type="llm", config={}),
        organization=SimpleNamespace(id="org-1"),
    )
    run.eval_template = run.user_eval_metric.template
    run.futureagi_eval = False
    run.source_configs = None
    run._resolved_version = None
    run.source = "dataset"
    run.source_id = "dataset-1"

    denied = SimpleNamespace(allowed=False, reason="Large quota reached")
    with (
        patch(
            "model_hub.views.eval_runner.read_evaluation_workspace", return_value=None
        ),
        patch.object(EvaluationRunner, "_get_input_token_count", return_value=1),
        patch.object(EvaluationRunner, "_prepare_mapping_data", return_value=([], {})),
        patch.object(
            EvaluationRunner,
            "map_fields",
            return_value={"recording": "https://cdn.example/call.wav"},
        ),
        patch("ee.usage.services.metering.check_usage", return_value=denied),
        patch(
            "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request"
        ) as logged,
        pytest.raises(EvalConfigError, match="Large quota reached"),
    ):
        run._handle_api_call(SimpleNamespace(id="row-1"), {}, {})

    logged.assert_not_called()


@pytest.mark.requires_ee
def test_dataset_runner_emit_cell_usage_bills_routed_large_model():
    pytest.importorskip("ee.usage.services.emitter")
    from model_hub.views.eval_runner import EvaluationRunner

    config = Mock()
    config.get_eval_per_run_fee.return_value = 0.0005
    config.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100

    run = EvaluationRunner.__new__(EvaluationRunner)
    run.user_eval_metric = SimpleNamespace(
        id="metric-1",
        model="turing_flash",
        config={},
        template=SimpleNamespace(id="template-1"),
        organization=SimpleNamespace(id="org-1"),
    )
    run.organization_id = "org-1"
    run.eval_template = SimpleNamespace(eval_type="llm", config={}, model=None)
    run.source = "dataset"
    run.source_id = "dataset-1"
    run.replace_column_id = "column-1"

    instance = SimpleNamespace(
        cost={"total_cost": 0.0},
        token_usage={},
        _effective_model="turing_large",
    )
    log = SimpleNamespace(log_id="log-1")
    with (
        patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        patch("model_hub.views.eval_runner._emit_jev_usage", return_value=False),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        run._emit_cell_usage(instance, log, SimpleNamespace(id="row-1"))

    emit.assert_called_once()
    assert emit.call_args.args[0].event_type == "turing_large_evaluator"


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("model_used", "effective_model"),
    [
        ("turing_large", "turing_large"),
        (None, "turing_large_xl"),
    ],
)
def test_tracer_emit_eval_billing_bills_routed_large_model(model_used, effective_model):
    pytest.importorskip("ee.usage.services.emitter")
    from tracer.utils.eval import _emit_eval_billing

    config = Mock()
    config.get_eval_per_run_fee.return_value = 0.0005
    config.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100

    emitted = []
    with (
        patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        _emit_eval_billing(
            org_id="org-1",
            api_call_type="turing_flash_evaluator",
            source_id="eval-1",
            target_type="span",
            result=SimpleNamespace(
                model_used=model_used,
                cost={"total_cost": 0.0},
                token_usage={},
                evaluator=SimpleNamespace(_effective_model=effective_model),
            ),
            custom_eval_config=SimpleNamespace(model="turing_flash"),
            ws_id=None,
            api_call_log_row=None,
            model="turing_flash",
        )

    assert len(emitted) == 1
    assert emitted[0].event_type == "turing_large_evaluator"
    assert emitted[0].properties["model"] == (model_used or effective_model)


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("model", "api_call_type"),
    [
        ("turing_flash", "turing_flash_evaluator"),
        ("turing_small", "turing_small_evaluator"),
    ],
)
def test_tracer_emit_eval_billing_preserves_configured_model_when_not_routed(
    model, api_call_type
):
    pytest.importorskip("ee.usage.services.emitter")
    from tracer.utils.eval import _emit_eval_billing

    config = Mock()
    config.get_eval_per_run_fee.return_value = 0.0005
    config.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100

    emitted = []
    with (
        patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        _emit_eval_billing(
            org_id="org-1",
            api_call_type=api_call_type,
            source_id="eval-1",
            target_type="span",
            result=SimpleNamespace(
                model_used="stub-model",
                cost={"total_cost": 0.0},
                token_usage={},
            ),
            custom_eval_config=SimpleNamespace(model=model),
            ws_id=None,
            api_call_log_row=None,
            model=model,
        )

    assert len(emitted) == 1
    assert emitted[0].event_type == api_call_type
    assert emitted[0].properties["model"] == model
