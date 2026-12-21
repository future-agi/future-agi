"""Regression tests ensuring code/deterministic evals use the code_evaluator bucket."""

from __future__ import annotations

from types import SimpleNamespace

from sdk.utils.helpers import _get_api_call_type
from tfc.constants.api_calls import APICallTypeChoices


def test_code_eval_template_uses_code_evaluator_quota_bucket():
    code_template = SimpleNamespace(
        eval_type="code",
        name="custom_code_evaluation",
        model="turing_large",
        config={"eval_type_id": "CustomCodeEval"},
    )
    assert (
        _get_api_call_type("turing_large", template=code_template)
        == APICallTypeChoices.CODE_EVALUATOR.value
    )


def test_function_eval_template_uses_code_evaluator_quota_bucket():
    fn_template = SimpleNamespace(
        eval_type="function",
        name="regex",
        model="turing_large",
        config={"function_eval": True, "eval_type_id": "regex"},
    )
    assert (
        _get_api_call_type("turing_large", template=fn_template)
        == APICallTypeChoices.CODE_EVALUATOR.value
    )


def test_code_eval_not_promoted_to_turing_large_on_audio_inputs():
    code_template = SimpleNamespace(
        eval_type="code",
        name="my_code_eval",
        model="turing_flash",
        config={},
    )
    assert (
        _get_api_call_type(
            "turing_flash",
            template=code_template,
            detected_media_types={"input": "audio"},
        )
        == APICallTypeChoices.CODE_EVALUATOR.value
    )


def test_llm_eval_template_keeps_turing_large_quota_bucket():
    llm_template = SimpleNamespace(
        eval_type="llm",
        name="groundedness",
        model="turing_large",
        config={"eval_type_id": "AgentEvaluator"},
    )
    assert (
        _get_api_call_type("turing_large", template=llm_template)
        == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    )
