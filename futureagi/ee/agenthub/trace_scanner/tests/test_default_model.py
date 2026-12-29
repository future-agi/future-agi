"""Regression tests for the trace-scanner default model.

Verifies that TraceScanner defaults to an active Vertex Gemini model routed by
the repository's Error Feed gateway config and forwards that model on both the
gateway and fallback invocation paths.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from agentic_eval.core.utils.model_config import LiteLlmProvider, ModelConfig
from ee.agenthub.trace_scanner.scanner import _DEFAULT_SCANNER_MODEL, TraceScanner

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[5]
ERROR_FEED_GATEWAY_CONFIG = (
    REPO_ROOT / "agentcc-gateway" / "config.error-feed-vertex.example.yaml"
)
GATEWAY_MODELDB = (
    REPO_ROOT / "agentcc-gateway" / "internal" / "modeldb" / "litellm.json"
)


def test_default_scanner_model_is_routed_and_not_deprecated():
    scanner = TraceScanner()

    assert _DEFAULT_SCANNER_MODEL.model_name == "vertex_ai/gemini-3.8-flash"
    assert scanner.model_config.model_name == "vertex_ai/gemini-3.8-flash"
    assert scanner.model_config.provider == LiteLlmProvider.VERTEX_AI.value
    assert scanner.model_config.vertex_location == "global"

    error_feed_config = yaml.safe_load(ERROR_FEED_GATEWAY_CONFIG.read_text())
    error_feed_models = error_feed_config["providers"]["vertex_ai_global"]["models"]
    assert scanner.model_config.model_name in error_feed_models

    modeldb = json.loads(GATEWAY_MODELDB.read_text())
    assert scanner.model_config.model_name in modeldb
    assert not modeldb[scanner.model_config.model_name].get("deprecation_date")


def test_invoke_llm_passes_default_model_to_gateway_client():
    captured: dict[str, Any] = {}

    def _capture_raw(_client: Any, **kwargs: Any) -> SimpleNamespace:
        captured.update(kwargs)
        message = SimpleNamespace(content='{"dimensions": {}}')
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=None,
        )
        return SimpleNamespace(response=response, cost_usd=0.0)

    with (
        patch(
            "ee.agenthub.trace_scanner.scanner.get_gateway_client",
            return_value=object(),
        ),
        patch(
            "ee.agenthub.trace_scanner.scanner.call_llm_raw",
            side_effect=_capture_raw,
        ),
    ):
        output = TraceScanner()._invoke_llm([{"role": "user", "content": "scan"}])

    assert output == '{"dimensions": {}}'
    assert captured["model"] == "vertex_ai/gemini-3.8-flash"


def test_invoke_llm_passes_default_model_to_oss_fallback():
    captured: dict[str, Any] = {}

    def _capture_fallback(**kwargs: Any) -> str:
        captured.update(kwargs)
        return '{"dimensions": {}}'

    with (
        patch(
            "ee.agenthub.trace_scanner.scanner.get_gateway_client",
            return_value=None,
        ),
        patch(
            "ee.agenthub.trace_scanner.scanner.gateway_call_llm",
            side_effect=_capture_fallback,
        ),
    ):
        output = TraceScanner()._invoke_llm([{"role": "user", "content": "scan"}])

    assert output == '{"dimensions": {}}'
    assert captured["model"] == "vertex_ai/gemini-3.8-flash"


def test_explicit_model_config_override_is_preserved():
    custom_config = ModelConfig(
        provider=LiteLlmProvider.VERTEX_AI.value,
        model_name="vertex_ai/gemini-3.7-flash",
        temperature=0.1,
        max_tokens=4096,
        vertex_location="global",
    )
    scanner = TraceScanner(model_config=custom_config)

    assert scanner.model_config is custom_config
