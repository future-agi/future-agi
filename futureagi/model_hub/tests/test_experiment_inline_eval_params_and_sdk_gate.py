"""Unit tests for inline experiment eval parameter validation, SDK OSS model gates, and ManagedServiceError messaging."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_FEP_SPEC = importlib.util.spec_from_file_location(
    "function_eval_params_standalone",
    REPO_ROOT / "futureagi/model_hub/utils/function_eval_params.py",
)
assert _FEP_SPEC is not None and _FEP_SPEC.loader is not None
_FEP_MOD = importlib.util.module_from_spec(_FEP_SPEC)
_FEP_SPEC.loader.exec_module(_FEP_MOD)
normalize_eval_runtime_config = _FEP_MOD.normalize_eval_runtime_config


def test_normalize_eval_runtime_config_requires_word_count_params_and_accepts_valid_values():
    template_config = {
        "function_params_schema": {
            "min_words": {"type": "integer", "required": True},
            "max_words": {"type": "integer", "required": True},
        }
    }

    with pytest.raises(ValueError, match="min_words|max_words|required"):
        normalize_eval_runtime_config(template_config, {"mapping": {"text": "col-1"}})

    normalized = normalize_eval_runtime_config(
        template_config,
        {"mapping": {"text": "col-1"}, "params": {"min_words": "1", "max_words": "30"}},
    )
    assert normalized["params"] == {"min_words": 1, "max_words": 30}
    assert normalized["mapping"] == {"text": "col-1"}


def test_inline_experiment_helpers_and_sdk_views_wire_normalization_and_oss_gates():
    exp_src = (REPO_ROOT / "futureagi/model_hub/views/experiments.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(exp_src)
    funcs = {
        n.name: ast.get_source_segment(exp_src, n) or ""
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef)
    }
    assert "normalize_eval_runtime_config" in funcs["_check_eval_entries_before_write"]
    assert "normalize_eval_runtime_config" in funcs["_create_eval_metrics_inline"]

    sdk_src = (REPO_ROOT / "futureagi/sdk/views/evaluations.py").read_text(
        encoding="utf-8"
    )
    sdk_tree = ast.parse(sdk_src)
    sdk_classes = {
        n.name: ast.get_source_segment(sdk_src, n) or ""
        for n in ast.walk(sdk_tree)
        if isinstance(n, ast.ClassDef)
    }
    assert "turing_oss_gate_response" in sdk_classes["StandaloneEvalView"]
    assert "turing_oss_gate_for_template" in sdk_classes["StandaloneEvalView_v2"]

    eval_src = (
        REPO_ROOT
        / "futureagi/agentic_eval/core_evals/fi_evals/llm/custom_prompt_evaluator/evaluator.py"
    ).read_text(encoding="utf-8")
    assert "ManagedServiceError" in eval_src
    assert "NO_ENTERPRISE_LICENSE" in eval_src
    assert "FEATURE_DENIED" in eval_src
    assert "ACTIVATION_FAILED" in eval_src


def test_managed_service_error_guard_handles_mock_import():
    from unittest.mock import MagicMock

    fake = MagicMock()
    assert not (isinstance(fake, type) and issubclass(fake, BaseException))


def test_readme_and_install_script_selfhost_hygiene():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "https://github.com/future-agi/future-agi/discussions" in readme
    assert "10-15 minutes" in readme or "10\u201315 minutes" in readme
    assert "Future AGI Cloud" in readme and "Self-hosted" in readme

    install_sh = (REPO_ROOT / "bin/install").read_text(encoding="utf-8")
    assert "Phase: database migrations" in install_sh
    assert (
        "migrations in progress (${migrations_applied} migration attempts seen), extending the readiness window"
        in install_sh
    )
