"""Tests for model serving configuration and health endpoint defaults."""

import asyncio

import httpx
import pytest
from app import main as serving_main
from app.servable_models import embedding_model, embedding_models
from app.servable_models.constants import trust_remote_code_enabled
from app.v1.endpoints import health_check


def test_trust_remote_code_defaults_to_false_and_respects_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TRUST_REMOTE_CODE", raising=False)
    assert trust_remote_code_enabled() is False

    for disabled in ("", "false", "0", "yes"):
        monkeypatch.setenv("TRUST_REMOTE_CODE", disabled)
        assert trust_remote_code_enabled() is False

    for enabled in ("true", "TRUE", " True "):
        monkeypatch.setenv("TRUST_REMOTE_CODE", enabled)
        assert trust_remote_code_enabled() is True


def test_embedding_model_passes_trust_remote_code_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []

    class FakeSentenceTransformer:
        def __init__(self, model_name: str, **kwargs):
            calls.append((model_name, kwargs))

    monkeypatch.setattr(
        embedding_model, "SentenceTransformer", FakeSentenceTransformer
    )
    previous = embedding_model.EmbeddingModel._model_instance
    try:
        monkeypatch.delenv("TRUST_REMOTE_CODE", raising=False)
        embedding_model.EmbeddingModel._model_instance = None
        embedding_model.EmbeddingModel()
        assert calls[-1][1] == {"trust_remote_code": False}

        monkeypatch.setenv("TRUST_REMOTE_CODE", "true")
        embedding_model.EmbeddingModel._model_instance = None
        embedding_model.EmbeddingModel()
        assert calls[-1][1] == {"trust_remote_code": True}
    finally:
        embedding_model.EmbeddingModel._model_instance = previous


def test_builtin_embedding_models_pass_trust_remote_code_false_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict]] = []

    def fake_sbert(model_name: str, **kwargs):
        calls.append(("SentenceTransformer", model_name, kwargs))
        return object()

    def make_loader(label: str):
        def _loader(model_name: str, **kwargs):
            calls.append((label, model_name, kwargs))
            return object()

        return _loader

    monkeypatch.delenv("TRUST_REMOTE_CODE", raising=False)
    monkeypatch.setattr(embedding_models, "SentenceTransformer", fake_sbert)
    monkeypatch.setattr(
        embedding_models.Wav2Vec2Model,
        "from_pretrained",
        staticmethod(make_loader("Wav2Vec2Model")),
    )
    monkeypatch.setattr(
        embedding_models.Wav2Vec2Processor,
        "from_pretrained",
        staticmethod(make_loader("Wav2Vec2Processor")),
    )
    monkeypatch.setattr(
        embedding_models.CLIPModel,
        "from_pretrained",
        staticmethod(make_loader("CLIPModel")),
    )
    monkeypatch.setattr(
        embedding_models.AutoProcessor,
        "from_pretrained",
        staticmethod(make_loader("AutoProcessor")),
    )

    saved = (
        embedding_models.TextEmbeddingModel._model_instance,
        embedding_models.ImageEmbeddingModel._model_instance,
        embedding_models.AudioEmbeddingModel._model_instance,
        embedding_models.ImageTextEmbeddingModel._model_instance,
        embedding_models.ImageTextEmbeddingModel._processor_instance,
        embedding_models.SynDataEmbeddingModel._model_instance,
    )
    try:
        embedding_models.TextEmbeddingModel._model_instance = None
        embedding_models.ImageEmbeddingModel._model_instance = None
        embedding_models.AudioEmbeddingModel._model_instance = None
        embedding_models.ImageTextEmbeddingModel._model_instance = None
        embedding_models.ImageTextEmbeddingModel._processor_instance = None
        embedding_models.SynDataEmbeddingModel._model_instance = None

        embedding_models.TextEmbeddingModel()
        embedding_models.ImageEmbeddingModel()
        embedding_models.AudioEmbeddingModel()
        embedding_models.ImageTextEmbeddingModel()
        embedding_models.SynDataEmbeddingModel()
    finally:
        (
            embedding_models.TextEmbeddingModel._model_instance,
            embedding_models.ImageEmbeddingModel._model_instance,
            embedding_models.AudioEmbeddingModel._model_instance,
            embedding_models.ImageTextEmbeddingModel._model_instance,
            embedding_models.ImageTextEmbeddingModel._processor_instance,
            embedding_models.SynDataEmbeddingModel._model_instance,
        ) = saved

    assert len(calls) == 7
    for label, _, kwargs in calls:
        assert kwargs == {"trust_remote_code": False}, label


def test_docs_and_cors_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENABLE_DOCS", raising=False)
    assert serving_main.docs_enabled() is False

    monkeypatch.setenv("ENABLE_DOCS", "true")
    assert serving_main.docs_enabled() is True

    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    assert serving_main.configured_cors_origins() == []

    monkeypatch.setenv("CORS_ORIGINS", " ,  ")
    assert serving_main.configured_cors_origins() == []

    monkeypatch.setenv(
        "CORS_ORIGINS", "https://app.example.com, https://admin.example.com "
    )
    assert serving_main.configured_cors_origins() == [
        "https://app.example.com",
        "https://admin.example.com",
    ]


def test_docs_routes_disabled_and_v1_health_returns_status_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MODEL_SERVING_API_TOKEN", raising=False)
    monkeypatch.delenv("MODEL_SERVING_API_TOKEN_FILE", raising=False)

    assert serving_main.app.docs_url is None
    assert serving_main.app.redoc_url is None
    assert serving_main.app.openapi_url is None
    assert asyncio.run(health_check()) == {"status": "healthy"}

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=serving_main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as cli:
            docs_resp = await cli.get("/docs")
            redoc_resp = await cli.get("/redoc")
            openapi_resp = await cli.get("/openapi.json")
            health_resp = await cli.get("/model/v1/health")

        assert docs_resp.status_code == 404
        assert redoc_resp.status_code == 404
        assert openapi_resp.status_code == 404
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "healthy"}

    asyncio.run(scenario())
