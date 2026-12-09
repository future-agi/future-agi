"""The OpenRouter client is built only with an OpenRouter key.

The OpenAI SDK reads ``OPENAI_API_KEY`` when ``api_key`` is ``None``, so a
missing ``OPENROUTER_API_KEY`` must raise before the client is constructed.
"""

from unittest.mock import patch

import pytest

from ee.experiments.src.agent import metadata_generator

pytestmark = pytest.mark.requires_ee

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def test_missing_openrouter_key_raises_before_building_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-platform-openai-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    with (
        patch.object(metadata_generator, "OpenAI") as client_cls,
        pytest.raises(ValueError, match="OPENROUTER_API_KEY"),
    ):
        metadata_generator.MetadataGenerator()

    client_cls.assert_not_called()


def test_openrouter_key_is_sent_to_openrouter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-platform-openai-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    with patch.object(metadata_generator, "OpenAI") as client_cls:
        metadata_generator.MetadataGenerator()

    client_cls.assert_called_once_with(
        base_url=OPENROUTER_BASE_URL, api_key="test-openrouter-key"
    )
