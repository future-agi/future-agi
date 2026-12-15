"""End-to-end eval media-fetch SSRF protection tests (unblocked with BYOK judge)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from agentic_eval.core.llm.audio_utils import download_audio_url_to_base64
from agentic_eval.core.utils.functions import (
    detect_input_type,
    download_audio_to_base64,
    download_image_to_base64,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.file_processor import (
    _extract_pdf_text,
    _fetch_text_content,
)
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from evaluations.engine.instance import create_eval_instance
from evaluations.engine.preprocessing import preprocess_inputs
from integrations.services.credentials import CredentialManager
from model_hub.models.choices import OwnerChoices
from tfc.utils.ssrf_guard import SsrfBlocked

_BLOCKED_URLS = [
    "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "http://127.0.0.1:8080/internal/secret",
    "http://[fd00:ec2::254]/latest/meta-data/",
]


@pytest.mark.parametrize("blocked_url", _BLOCKED_URLS)
def test_audio_and_image_download_block_ssrf_before_network(blocked_url):
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        with pytest.raises(SsrfBlocked):
            download_audio_to_base64(blocked_url)
        with pytest.raises(SsrfBlocked):
            download_audio_url_to_base64(f"{blocked_url}.mp3")
        with pytest.raises(SsrfBlocked):
            download_image_to_base64(blocked_url)
        mock_pool.assert_not_called()


@pytest.mark.parametrize("blocked_url", _BLOCKED_URLS)
def test_file_processor_and_detect_input_type_block_ssrf_before_network(blocked_url):
    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        assert _extract_pdf_text(blocked_url) is None
        assert _fetch_text_content(blocked_url) is None
        with pytest.raises(MediaNotAccessibleError):
            detect_input_type(blocked_url)
        mock_pool.assert_not_called()


@pytest.mark.parametrize("blocked_url", _BLOCKED_URLS)
def test_detect_and_build_media_blocks_propagates_media_not_accessible_for_untyped_field(
    blocked_url,
):
    """Stage-2 detection in llm_payloads must not swallow MediaNotAccessibleError."""
    from agentic_eval.core.utils.llm_payloads import detect_and_build_media_blocks

    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        with pytest.raises(MediaNotAccessibleError):
            detect_and_build_media_blocks(
                inputs={"input": blocked_url},
                required_keys=["input"],
                input_data_types={},
            )
        mock_pool.assert_not_called()


def test_clip_preprocess_never_forwards_ssrf_refused_url_to_serving():
    mock_serving_client = MagicMock()
    with (
        patch("evaluations.engine.preprocessing.require_serving"),
        patch(
            "agentic_eval.core.embeddings.embedding_manager.model_manager",
            new=MagicMock(serving_client=mock_serving_client),
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool,
    ):
        result = preprocess_inputs(
            "clip_score",
            {
                "images": "http://169.254.169.254/latest/meta-data/",
                "text": "a photo of a cat",
            },
        )

    assert "_image_embeddings" not in result
    mock_serving_client.embed_image_text.assert_not_called()
    mock_pool.assert_not_called()


@pytest.mark.django_db
def test_byok_openrouter_judge_media_fetch_blocks_imds_end_to_end(monkeypatch):
    """Exercise full user eval-judge setup with OpenRouter BYOK key and verify
    internal/IMDS media URLs are refused by ssrf_guard before any outbound call."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    org_id = uuid4()
    ws_id = uuid4()
    encrypted = CredentialManager().encrypt(
        {"api_key": "openrouter-ssrf-e2e-test-credential"}
    )
    gw_row = SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        workspace_id=None,
        provider_name="openrouter",
        encrypted_credentials=encrypted,
        extra_config={},
        base_url="",
        is_active=True,
        deleted=False,
    )

    class _Rows(list):
        def filter(self, **kw):
            return _Rows(
                r
                for r in self
                if (
                    not kw.get("workspace_id__isnull")
                    or getattr(r, "workspace_id", None) is None
                )
            )

        def first(self):
            return self[0] if self else None

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=_Rows([SimpleNamespace(id=org_id)]),
        ),
        patch(
            "agentcc.models.provider_credential.AgentccProviderCredential.no_workspace_objects.filter",
            return_value=_Rows([gw_row]),
        ),
        patch(
            "model_hub.services.gateway_provider_keys._workspace_allowed_for_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
            side_effect=__import__(
                "model_hub.models.custom_models", fromlist=["CustomAIModel"]
            ).CustomAIModel.DoesNotExist,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.filter",
            return_value=SimpleNamespace(values=lambda *a, **kw: []),
        ),
        patch.object(LiteLLMModelManager, "_find_api_key_entry", return_value=None),
    ):
        template = SimpleNamespace(
            id=uuid4(),
            name="byok-media-ssrf-judge",
            owner=OwnerChoices.USER.value,
            organization=SimpleNamespace(id=org_id),
            workspace=SimpleNamespace(id=ws_id),
            workspace_id=ws_id,
            choices=None,
            multi_choice=False,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "model": "openrouter/openai/gpt-4o-mini",
                "rule_prompt": "Inspect media {{audio_url}}.",
                "output": "Pass/Fail",
                "required_keys": ["audio_url"],
            },
        )
        evaluator, _ = create_eval_instance(
            CustomPromptEvaluator,
            template,
            model="openrouter/openai/gpt-4o-mini",
            organization_id=str(org_id),
            workspace_id=str(ws_id),
        )
        assert evaluator.provider == "openrouter"
        assert evaluator.llm_client is not None

    with patch("tfc.utils.ssrf_guard._open_pinned_pool") as mock_pool:
        with pytest.raises(SsrfBlocked):
            download_audio_url_to_base64(
                "http://169.254.169.254/latest/meta-data/a.mp3"
            )
        mock_pool.assert_not_called()
