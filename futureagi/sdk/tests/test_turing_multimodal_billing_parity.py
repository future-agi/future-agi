"""Unit tests verifying routed Turing audio/PDF billing & usage parity."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentic_eval.core.utils.functions import detect_input_type
from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from sdk.utils.helpers import (
    _get_api_call_type,
    _get_billing_event_type,
    _promote_routed_turing_api_call_type,
    _reconcile_turing_api_call_type,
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
        (
            {"input": '["https://storage.example/recordings/call.wav"]'},
            None,
        ),
        (
            {
                "input": [
                    "https://storage.example/recordings/a.wav",
                    "https://storage.example/recordings/b.mp3",
                ]
            },
            None,
        ),
        (
            {"raw": '{"bytes": "b\'RIFF\\x00\\x00\\x00\\x00WAVEfmt \'"}'},
            None,
        ),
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
    ("model", "mappings", "runtime_config", "inputs_as_text", "template", "expected"),
    [
        (
            "turing_flash",
            {"input": "plain text"},
            None,
            False,
            None,
            "turing_flash_evaluator",
        ),
        (
            "turing_small",
            {"img": "https://cdn.example/photo.png"},
            None,
            False,
            None,
            "turing_small_evaluator",
        ),
        (
            "turing_flash",
            {"video": "https://cdn.example/clip.webm"},
            None,
            False,
            None,
            "turing_flash_evaluator",
        ),
        (
            "turing_flash",
            {"input": "https://cdn.example/call.wav"},
            None,
            True,
            None,
            "turing_flash_evaluator",
        ),
        (
            "turing_small",
            {"input": "https://cdn.example/call.wav"},
            {"inputs_as_text": True},
            False,
            None,
            "turing_small_evaluator",
        ),
        # Evaluator skips dicts, raw bytes, mixed lists, non-required keys,
        # and explicit image overrides; billing detector must match.
        (
            "turing_flash",
            {
                "input": {
                    "recording_url": "https://cdn.example/call.wav",
                    "transcript": "hi",
                }
            },
            None,
            False,
            None,
            "turing_flash_evaluator",
        ),
        (
            "turing_flash",
            {"input": ["https://cdn.example/call.wav", "plain text"]},
            None,
            False,
            None,
            "turing_flash_evaluator",
        ),
        (
            "turing_flash",
            {"raw": b"RIFF\x00\x00\x00\x00WAVEfmt "},
            None,
            False,
            None,
            "turing_flash_evaluator",
        ),
        (
            "turing_flash",
            {"text": "hi", "unmapped_audio": "https://cdn.example/call.wav"},
            None,
            False,
            SimpleNamespace(config={"required_keys": ["text"]}, model=None),
            "turing_flash_evaluator",
        ),
        (
            "turing_flash",
            {"input": "https://cdn.example/call.wav"},
            {"input_data_types": {"input": "image"}},
            False,
            None,
            "turing_flash_evaluator",
        ),
    ],
)
def test_get_api_call_type_keeps_flash_or_small_when_not_routed(
    model, mappings, runtime_config, inputs_as_text, template, expected
):
    call_type = _get_api_call_type(
        model,
        template=template,
        runtime_config=runtime_config,
        mappings=mappings,
        inputs_as_text=inputs_as_text,
    )
    assert call_type == expected


def test_detect_input_type_recognizes_pdf_data_uri():
    assert detect_input_type("data:application/pdf;base64,JVBERi0xLjQ=") == {
        "type": "pdf"
    }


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
@pytest.mark.parametrize(
    ("initial_type", "effective_model", "expected_type"),
    [
        ("turing_flash_evaluator", "turing_large", "turing_large_evaluator"),
        ("turing_large_evaluator", "turing_flash", "turing_flash_evaluator"),
    ],
)
def test_reconcile_turing_api_call_type_updates_log_and_event_to_actual_model(
    initial_type, effective_model, expected_type
):
    pytest.importorskip("ee.usage.models.usage")
    expected_obj = SimpleNamespace(name=expected_type)
    log_row = SimpleNamespace(
        api_call_type=SimpleNamespace(name=initial_type),
        save=Mock(),
    )
    evaluator = SimpleNamespace(_effective_model=effective_model)

    with patch(
        "ee.usage.models.usage.APICallType.objects.get", return_value=expected_obj
    ) as get_type:
        reconciled = _reconcile_turing_api_call_type(
            initial_type,
            "turing_flash",
            evaluator=evaluator,
            api_call_log_row=log_row,
        )

    assert reconciled == expected_type
    get_type.assert_called_once_with(name=expected_type)
    assert log_row.api_call_type is expected_obj
    log_row.save.assert_called_once_with(update_fields=["api_call_type"])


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
@pytest.mark.parametrize("detected_kind", ["audio", "pdf"])
def test_log_and_deduct_cost_for_api_request_promotes_extensionless_media(
    detected_kind,
):
    usage_entries = pytest.importorskip("ee.usage.utils.usage_entries")
    org = SimpleNamespace(id="org-1")
    created_row = SimpleNamespace(status="processing")
    seen_types: list[str] = []

    def _fake_get_type(name):
        seen_types.append(name)
        return SimpleNamespace(name=name)

    with (
        patch.object(
            usage_entries,
            "detect_input_type",
            return_value={"type": detected_kind},
        ),
        patch.object(usage_entries, "process_audio", return_value=2.0),
        patch.object(usage_entries, "_connect_usage_databases"),
        patch.object(
            usage_entries.APICallType.objects, "get", side_effect=_fake_get_type
        ),
        patch.object(
            usage_entries,
            "check_if_api_call_is_rate_limited",
            return_value=(False, {}),
        ),
        patch.object(
            usage_entries,
            "check_if_api_call_is_billing_api_call",
            return_value=False,
        ),
        patch.object(
            usage_entries.APICallLog.objects, "create", return_value=created_row
        ) as create_log,
    ):
        row = usage_entries.log_and_deduct_cost_for_api_request(
            org,
            "turing_flash_evaluator",
            config={
                "mappings": {"recording": "https://cdn.example/no-ext"},
                "required_keys": ["recording"],
            },
            source="eval_playground",
            source_id="tmpl-1",
        )

    assert row is created_row
    assert seen_types == ["turing_large_evaluator"]
    assert create_log.call_args.kwargs["api_call_type"].name == "turing_large_evaluator"


@pytest.mark.requires_ee
def test_log_and_deduct_cost_for_api_request_keeps_flash_for_dict_with_audio_url():
    usage_entries = pytest.importorskip("ee.usage.utils.usage_entries")
    org = SimpleNamespace(id="org-1")
    created_row = SimpleNamespace(status="processing")
    seen_types: list[str] = []

    def _fake_detect(val):
        if isinstance(val, dict):
            return {"recording_url": "audio", "transcript": "text"}
        if isinstance(val, str) and val.endswith(".wav"):
            return {"type": "audio"}
        return {"type": "text"}

    def _fake_get_type(name):
        seen_types.append(name)
        return SimpleNamespace(name=name)

    with (
        patch.object(usage_entries, "detect_input_type", side_effect=_fake_detect),
        patch.object(usage_entries, "process_audio", return_value=2.0),
        patch.object(usage_entries, "_connect_usage_databases"),
        patch.object(
            usage_entries.APICallType.objects, "get", side_effect=_fake_get_type
        ),
        patch.object(
            usage_entries,
            "check_if_api_call_is_rate_limited",
            return_value=(False, {}),
        ),
        patch.object(
            usage_entries,
            "check_if_api_call_is_billing_api_call",
            return_value=False,
        ),
        patch.object(
            usage_entries.APICallLog.objects, "create", return_value=created_row
        ) as create_log,
    ):
        usage_entries.log_and_deduct_cost_for_api_request(
            org,
            "turing_flash_evaluator",
            config={
                "mappings": {
                    "input": {
                        "recording_url": "https://cdn.example/call.wav",
                        "transcript": "hi",
                    }
                },
                "required_keys": ["input"],
            },
            source="tracer",
            source_id="tmpl-1",
        )

    assert seen_types == ["turing_flash_evaluator"]
    assert create_log.call_args.kwargs["api_call_type"].name == "turing_flash_evaluator"


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("mappings", "effective_model", "expected_type"),
    [
        (
            {"recording": "https://cdn.example/call.wav"},
            "turing_large",
            "turing_large_evaluator",
        ),
        (
            {
                "recording": {
                    "recording_url": "https://cdn.example/call.wav",
                    "transcript": "hi",
                }
            },
            "turing_flash",
            "turing_flash_evaluator",
        ),
    ],
)
def test_playground_run_eval_func_enforces_and_bills_routed_model(
    mappings, effective_model, expected_type
):
    pytest.importorskip("ee.usage.services.metering")
    from model_hub.views.utils import evals as evals_module

    template = SimpleNamespace(
        id="tmpl-1",
        name="custom_audio_eval",
        eval_type="llm",
        model="turing_flash",
        config={"output": "Pass/Fail", "required_keys": ["recording"]},
    )
    org = SimpleNamespace(id="org-1")
    runner = Mock()
    runner.map_fields.side_effect = (
        lambda required_field, mapping, **_kw: dict(
            zip(required_field, mapping, strict=False)
        )
    )
    runner.format_output.return_value = "Passed"

    eval_instance = SimpleNamespace(
        _effective_model=effective_model,
        cost={"total_cost": 0.001},
        token_usage={},
        run=Mock(
            return_value=SimpleNamespace(
                eval_results=[
                    {
                        "data": "Pass",
                        "failure": False,
                        "reason": "ok",
                        "runtime": 10,
                        "model": effective_model,
                        "metrics": [],
                        "metadata": {},
                    }
                ]
            )
        ),
    )

    log_row = SimpleNamespace(
        log_id="log-1",
        status="processing",
        config=json.dumps({}),
        api_call_type=SimpleNamespace(name=expected_type),
        save=Mock(),
    )
    checked: list[tuple[str, str]] = []
    emitted = []
    billing_cfg = Mock()
    billing_cfg.get_eval_per_run_fee.return_value = 0.0005
    billing_cfg.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100

    def _allow(org_id, event_type, amount=0):
        checked.append((org_id, event_type))
        return SimpleNamespace(allowed=True, reason="")

    with (
        patch.object(
            evals_module,
            "_prepare_eval_template_for_call",
            return_value=(template, None, False),
        ),
        patch.object(
            evals_module,
            "_build_eval_setup",
            return_value=(runner, eval_instance, "CustomPromptEvaluator", False),
        ),
        patch("ee.usage.services.metering.check_usage", side_effect=_allow),
        patch.object(
            evals_module, "log_and_deduct_cost_for_api_request", return_value=log_row
        ) as logged,
        patch("model_hub.utils.eval_input_validation.validate_eval_inputs") as val_in,
        patch.object(evals_module, "validate_eval_configuration"),
        patch.object(evals_module, "_emit_jev_usage_billed", return_value=None),
        patch("ee.usage.services.config.BillingConfig.get", return_value=billing_cfg),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch.object(
            evals_module,
            "_canonical_playground_output",
            return_value={"output": "Passed"},
        ),
    ):
        val_in.side_effect = lambda _t, kw: (None, kw)
        evals_module.run_eval_func(
            config={},
            mappings=dict(mappings),
            template=template,
            org=org,
            model="turing_flash",
            with_examples=False,
        )

    assert checked == [("org-1", expected_type)]
    assert logged.call_args.kwargs["api_call_type"] == expected_type
    assert len(emitted) == 1
    assert emitted[0].event_type == expected_type


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("run_params", "expected_type"),
    [
        ({"recording": "https://cdn.example/call.wav"}, "turing_large_evaluator"),
        (
            {
                "recording": {
                    "recording_url": "https://cdn.example/call.wav",
                    "transcript": "hi",
                }
            },
            "turing_flash_evaluator",
        ),
    ],
)
def test_standalone_eval_metering_entry_point_matches_routing_detector(
    run_params, expected_type
):
    pytest.importorskip("ee.usage.services.metering")
    from sdk.utils import evaluations as sdk_evals

    user = SimpleNamespace(id="user-1")
    org = SimpleNamespace(id="org-1")
    template = SimpleNamespace(
        id="tmpl-1",
        eval_type="llm",
        model="turing_flash",
        config={"required_keys": ["recording"]},
    )
    checked: list[tuple[str, str]] = []
    log_row = SimpleNamespace(
        status="processing",
        api_call_type=SimpleNamespace(name=expected_type),
        save=Mock(),
    )

    def _allow(org_id, event_type, amount=0):
        checked.append((org_id, event_type))
        return SimpleNamespace(allowed=True, reason="")

    with (
        patch("ee.usage.services.metering.check_usage", side_effect=_allow),
        patch.object(
            sdk_evals, "log_and_deduct_cost_for_api_request", return_value=log_row
        ) as logged,
    ):
        row = sdk_evals._log_and_deduct_cost_for_standalone_eval(
            user=user,
            eval_template=template,
            is_futureagi_eval=False,
            run_params=run_params,
            model="turing_flash",
            organization=org,
        )

    assert row is log_row
    assert checked == [("org-1", expected_type)]
    assert logged.call_args.kwargs["api_call_type"] == expected_type


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("run_params", "effective_model", "expected_type", "expected_checked"),
    [
        (
            {"recording": "https://cdn.example/call.wav"},
            "turing_large",
            "turing_large_evaluator",
            [("org-1", "turing_large_evaluator")],
        ),
        (
            {
                "recording": {
                    "recording_url": "https://cdn.example/call.wav",
                    "transcript": "hi",
                }
            },
            "turing_flash",
            "turing_flash_evaluator",
            [],
        ),
    ],
)
def test_tracer_execute_evaluation_entry_point_aligns_quota_log_and_event(
    run_params, effective_model, expected_type, expected_checked
):
    pytest.importorskip("ee.usage.services.metering")
    from tracer.utils import eval as tracer_eval

    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    project = SimpleNamespace(id="proj-1", organization=org, workspace=workspace)
    span = SimpleNamespace(
        id="span-1",
        project_id="proj-1",
        project=project,
        trace=SimpleNamespace(id="trace-1"),
    )
    eval_template = SimpleNamespace(
        id="tmpl-1",
        name="tracer_audio_eval",
        template_type="single",
        eval_type="llm",
        model="turing_flash",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["recording"],
        },
        choices=None,
    )
    custom_cfg = SimpleNamespace(
        id="cfg-1",
        name="tracer_cfg",
        eval_template=eval_template,
        model="turing_flash",
        config={},
        kb_id=None,
    )
    log_row = SimpleNamespace(
        log_id="log-1",
        status="processing",
        config=json.dumps({}),
        api_call_type=SimpleNamespace(name=expected_type),
        save=Mock(),
    )
    engine_result = SimpleNamespace(
        data="Pass",
        failure=False,
        reason="ok",
        runtime=10,
        model_used=effective_model,
        metrics=[],
        metadata={},
        output_type="Pass/Fail",
        value="Passed",
        start_time=0.0,
        end_time=1.0,
        duration=1.0,
        cost={"total_cost": 0.0},
        token_usage={},
        evaluator=SimpleNamespace(_effective_model=effective_model),
    )

    checked: list[tuple[str, str]] = []
    emitted = []
    billing_cfg = Mock()
    billing_cfg.get_eval_per_run_fee.return_value = 0.0005
    billing_cfg.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100

    def _allow(org_id, event_type, amount=0):
        checked.append((org_id, event_type))
        return SimpleNamespace(allowed=True, reason="")

    with (
        patch.object(
            tracer_eval, "_load_scoped_custom_eval_config", return_value=custom_cfg
        ),
        patch.object(tracer_eval, "_require_span_trace_in_organization"),
        patch.object(
            tracer_eval, "_resolve_run_version", return_value=(None, eval_template)
        ),
        patch.object(
            tracer_eval,
            "_prepare_tracer_eval_template",
            return_value=(eval_template, None),
        ),
        patch.object(
            tracer_eval, "_inject_ground_truth", side_effect=lambda p, *_a, **_kw: p
        ),
        patch.object(tracer_eval, "_collect_run_warnings", return_value=[]),
        patch.object(tracer_eval, "_stamp_eval_version"),
        patch.object(tracer_eval, "span_eval_contexts", return_value={}),
        patch("ee.usage.services.metering.check_usage", side_effect=_allow),
        patch.object(
            tracer_eval, "log_and_deduct_cost_for_api_request", return_value=log_row
        ) as logged,
        patch("evaluations.engine.run_eval", return_value=engine_result),
        patch("ee.usage.services.config.BillingConfig.get", return_value=billing_cfg),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch.object(tracer_eval.transaction, "atomic", return_value=nullcontext()),
        patch(
            "tracer.services.eval_tasks.entries.in_engine_write_mode", return_value=True
        ),
        patch.object(tracer_eval, "_persist_eval_logger", return_value=None),
        patch(
            "model_hub.services.error_localizer_service.error_localizer_enabled",
            return_value=False,
        ),
    ):
        tracer_eval._execute_evaluation(
            observation_span_id="span-1",
            custom_eval_config_id="cfg-1",
            eval_task_id="task-1",
            type="observe",
            run_params=dict(run_params),
            observation_span=span,
        )

    assert checked == expected_checked
    assert logged.call_args.kwargs["api_call_type"] == expected_type
    assert len(emitted) == 1
    assert emitted[0].event_type == expected_type
    assert emitted[0].properties["model"] == effective_model


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    ("mapping", "expected_type"),
    [
        ({"recording": "https://cdn.example/call.wav"}, "turing_large_evaluator"),
        ({"doc": "https://cdn.example/spec.pdf"}, "turing_large_evaluator"),
        (
            {
                "recording": {
                    "recording_url": "https://cdn.example/call.wav",
                    "transcript": "hi",
                }
            },
            "turing_flash_evaluator",
        ),
    ],
)
def test_external_eval_langfuse_surface_aligns_quota_log_and_usage_event(
    mapping, expected_type
):
    pytest.importorskip("ee.usage.services.metering")
    from tracer.utils import external_eval as ext_eval

    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    template = SimpleNamespace(
        id="tmpl-1",
        eval_type="llm",
        model="turing_flash",
        config={"required_keys": list(mapping.keys())},
    )
    config = SimpleNamespace(
        id="ext-1",
        organization=org,
        workspace=workspace,
        model="turing_flash",
        eval_template=template,
        config={},
        mapping=mapping,
    )
    checked: list[tuple[str, str]] = []
    emitted = []
    log_row = SimpleNamespace(
        status="processing",
        api_call_type=SimpleNamespace(name=expected_type),
    )

    def _allow(org_id, event_type, amount=0):
        checked.append((org_id, event_type))
        return SimpleNamespace(allowed=True, reason="")

    with (
        patch("ee.usage.services.metering.check_usage", side_effect=_allow),
        patch.object(
            ext_eval, "log_and_deduct_cost_for_api_request", return_value=log_row
        ) as logged,
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        row = ext_eval._log_and_deduct_cost_for_external_eval(
            config,
            is_futureagi_eval=False,
            emit_usage=True,
            eval_template=template,
        )

    assert row is log_row
    assert checked == [("org-1", expected_type)]
    assert logged.call_args.kwargs["api_call_type"] == expected_type
    assert "mappings" not in logged.call_args.kwargs["config"]
    assert len(emitted) == 1
    assert emitted[0].event_type == expected_type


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
