"""Tests ensuring ModelLoader and 503 endpoints never leak internal details."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
from fastapi import HTTPException

SERVING_DIR = Path(__file__).resolve().parents[1]


def _load_serving_modules():
    """Load real load_model.py and endpoints.py with lightweight stubs for optional ML packages."""
    if str(SERVING_DIR) not in sys.path:
        sys.path.insert(0, str(SERVING_DIR))

    saved = {
        k: sys.modules.get(k)
        for k in list(sys.modules)
        if k == "app" or k.startswith("app.")
    }
    try:
        app_pkg = types.ModuleType("app")
        app_pkg.__path__ = [str(SERVING_DIR / "app")]
        config_pkg = types.ModuleType("app.config")
        settings_mod = types.ModuleType("app.config.settings")
        settings_mod.SUPPORTED_MODELS = ["text_embedding"]
        settings_mod.APPROVED_HUGGINGFACE_MODELS = frozenset({"all-mpnet-base-v2"})
        settings_mod.MODEL_NAME_TO_CLASS_MAPPING = {"text_embedding": object}

        servable_pkg = types.ModuleType("app.servable_models")

        class _DummyServing:
            pass

        servable_pkg.ModelServing = _DummyServing
        utils_pkg = types.ModuleType("app.utils")
        utils_pkg.__path__ = [str(SERVING_DIR / "app" / "utils")]
        v1_pkg = types.ModuleType("app.v1")
        v1_pkg.__path__ = [str(SERVING_DIR / "app" / "v1")]

        sys.modules["app"] = app_pkg
        sys.modules["app.config"] = config_pkg
        sys.modules["app.config.settings"] = settings_mod
        sys.modules["app.servable_models"] = servable_pkg
        sys.modules["app.utils"] = utils_pkg
        sys.modules["app.v1"] = v1_pkg

        def _exec_mod(name: str, rel: str):
            spec = importlib.util.spec_from_file_location(name, SERVING_DIR / rel)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            return mod

        _exec_mod("app.utils.request_params", "app/utils/request_params.py")
        load_model_mod = _exec_mod("app.utils.load_model", "app/utils/load_model.py")
        models_mod = _exec_mod("app.v1.models", "app/v1/models.py")
        endpoints_mod = _exec_mod("app.v1.endpoints", "app/v1/endpoints.py")
        return load_model_mod, endpoints_mod, models_mod
    finally:
        for k in list(sys.modules):
            if (k == "app" or k.startswith("app.")) and k not in saved:
                sys.modules.pop(k, None)
        for k, v in saved.items():
            if v is not None:
                sys.modules[k] = v


def test_model_loader_sanitizes_runtime_error_message():
    load_model_mod, _, _ = _load_serving_modules()
    ModelLoader = load_model_mod.ModelLoader
    secret_detail = (
        "/internal/vault/model_weights.bin failed with token=sk-secret-internal-123"
    )

    def _boom(**kwargs):
        raise OSError(secret_detail)

    model_name = "text_embedding"
    with (
        mock.patch.dict(ModelLoader._models, {}, clear=True),
        mock.patch.dict(ModelLoader._model_last_used, {}, clear=True),
        mock.patch.object(
            load_model_mod, "MODEL_NAME_TO_CLASS_MAPPING", {model_name: _boom}
        ),
        mock.patch.object(load_model_mod.request_params, "check_request_params"),
        mock.patch.object(
            load_model_mod.request_params,
            "instance_key",
            return_value=f"{model_name}#opaque-cache-key",
        ),
    ):
        with pytest.raises(RuntimeError) as caught:
            ModelLoader.get_model(model_name, api_key="sk-caller-secret")

    msg = str(caught.value)
    assert model_name in msg
    assert secret_detail not in msg
    assert "sk-secret-internal-123" not in msg
    assert "sk-caller-secret" not in msg
    assert "opaque-cache-key" not in msg


def test_infer_endpoint_returns_sanitized_503_without_internal_details():
    _, endpoints_mod, models_mod = _load_serving_modules()
    model_name = "text_embedding"
    internal_detail = "CUDA OOM at /srv/models/internal_path.pt with db_pass=topsecret"
    req = models_mod.InferModelRequest(input_type="text", data="hello")

    with mock.patch.object(
        endpoints_mod, "_load_model", side_effect=RuntimeError(internal_detail)
    ):
        with pytest.raises(HTTPException) as caught:
            endpoints_mod._infer_once(model_name, req)

    assert caught.value.status_code == 503
    assert caught.value.detail == "Model is temporarily unavailable"
    assert internal_detail not in str(caught.value.detail)
    assert "topsecret" not in str(caught.value.detail)
    assert "/srv/models" not in str(caught.value.detail)


@pytest.mark.parametrize(
    ("endpoint_name", "req_kwargs"),
    [
        ("embed_text", {"text": "hello"}),
        ("embed_image", {"image": "https://example.com/a.png"}),
        ("embed_audio", {"audio": "https://example.com/a.wav"}),
        ("embed_image_text", {"text": "hello"}),
        ("embed_syn_data", {"text": "hello"}),
    ],
)
def test_embedding_endpoints_return_generic_500_with_request_id(
    endpoint_name, req_kwargs
):
    import asyncio

    _, endpoints_mod, models_mod = _load_serving_modules()
    secret_boom = "upstream crash with bearer sk-internal-embed-secret-999"
    req = models_mod.InferModelRequest(**req_kwargs)
    handler = getattr(endpoints_mod, endpoint_name)

    async def _boom(*_args, **_kwargs):
        raise ZeroDivisionError(secret_boom)

    with mock.patch.object(endpoints_mod, "infer", side_effect=_boom):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(handler(req))

    assert caught.value.status_code == 500
    assert "request_id=" in str(caught.value.detail)
    assert secret_boom not in str(caught.value.detail)
    assert "sk-internal-embed-secret-999" not in str(caught.value.detail)
