"""Tests for optional bearer-token authentication on model serving routes."""

import asyncio
from pathlib import Path

import httpx
import pytest
from app import main as serving_main
from app.utils.auth import (
    configured_api_token,
    is_authorized_bearer,
    is_public_health_request,
)


@pytest.fixture(autouse=True)
def _clear_token_env(monkeypatch):
    monkeypatch.delenv("MODEL_SERVING_API_TOKEN", raising=False)
    monkeypatch.delenv("MODEL_SERVING_API_TOKEN_FILE", raising=False)


def _client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=serving_main.app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def test_public_health_paths_match_only_get_and_head():
    assert is_public_health_request("GET", "/health") is True
    assert is_public_health_request("HEAD", "/health") is True
    assert is_public_health_request("GET", "/") is True
    assert is_public_health_request("GET", "/model/v1/health") is True
    assert is_public_health_request("POST", "/health") is False
    assert is_public_health_request("GET", "/model/v1/models") is False
    assert is_public_health_request("POST", "/model/v1/embed") is False


def test_bearer_validation_checks_scheme_and_token():
    expected = "serving-token-alpha"
    assert is_authorized_bearer(f"Bearer {expected}", expected) is True
    assert is_authorized_bearer(f"bearer   {expected}  ", expected) is True
    assert is_authorized_bearer(None, expected) is False
    assert is_authorized_bearer("", expected) is False
    assert is_authorized_bearer("Bearer ", expected) is False
    assert is_authorized_bearer(f"Basic {expected}", expected) is False
    assert is_authorized_bearer("Bearer wrong-value", expected) is False


def test_configured_api_token_reads_file_fallback(monkeypatch, tmp_path: Path):
    assert configured_api_token() is None

    token_file = tmp_path / "serving-token"
    token_file.write_text("  file-token-value \n", encoding="utf-8")
    monkeypatch.setenv("MODEL_SERVING_API_TOKEN_FILE", str(token_file))

    assert configured_api_token() == "file-token-value"


def test_missing_or_empty_token_file_fails_closed(monkeypatch, tmp_path: Path):
    missing_file = tmp_path / "does-not-exist"
    empty_file = tmp_path / "empty-token"
    empty_file.write_text("   \n", encoding="utf-8")

    async def scenario(token_path: Path) -> None:
        monkeypatch.setenv("MODEL_SERVING_API_TOKEN_FILE", str(token_path))
        assert configured_api_token() == ""
        async with _client() as cli:
            health_resp = await cli.get("/health")
            models_resp = await cli.get("/model/v1/models")
            embed_resp = await cli.post(
                "/model/v1/embed",
                json={"text": "hello", "input_type": "text"},
                headers={"Authorization": "Bearer any-token"},
            )

        assert health_resp.status_code == 200
        assert models_resp.status_code == 503
        assert embed_resp.status_code == 503

    asyncio.run(scenario(missing_file))
    asyncio.run(scenario(empty_file))


def test_unset_token_allows_inference_and_listing_routes():
    async def scenario() -> None:
        async with _client() as cli:
            health_resp = await cli.get("/health")
            models_resp = await cli.get("/model/v1/models")

        assert health_resp.status_code == 200
        assert models_resp.status_code == 200

    asyncio.run(scenario())


def test_configured_token_protects_model_routes_and_keeps_health_open(monkeypatch):
    expected = "serving-token-123"
    monkeypatch.setenv("MODEL_SERVING_API_TOKEN", expected)

    async def scenario() -> None:
        async with _client() as cli:
            root_resp = await cli.get("/")
            health_resp = await cli.get("/health")
            v1_health_resp = await cli.get("/model/v1/health")

            unauth_models = await cli.get("/model/v1/models")
            wrong_models = await cli.get(
                "/model/v1/models",
                headers={"Authorization": "Bearer wrong-token"},
            )
            bad_scheme_models = await cli.get(
                "/model/v1/models",
                headers={"Authorization": f"Basic {expected}"},
            )
            unauth_embed = await cli.post(
                "/model/v1/embed",
                json={"text": "hello", "input_type": "text"},
            )
            auth_models = await cli.get(
                "/model/v1/models",
                headers={"Authorization": f"Bearer {expected}"},
            )

        assert root_resp.status_code == 200
        assert health_resp.status_code == 200
        assert v1_health_resp.status_code == 200

        for resp in (unauth_models, wrong_models, bad_scheme_models, unauth_embed):
            assert resp.status_code == 401
            assert resp.json() == {"detail": "Unauthorized"}
            assert resp.headers.get("www-authenticate") == "Bearer"

        assert auth_models.status_code == 200

    asyncio.run(scenario())
