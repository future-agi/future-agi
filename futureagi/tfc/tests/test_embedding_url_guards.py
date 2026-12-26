"""Regression tests for guarded URL downloads in embedding evals and CLIP paths."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
import yaml

from tfc.utils.ssrf_guard import BodyTooLarge, SsrfBlocked
from tfc.utils.storage_client import storage_endpoint_address

_EMBEDDING_SIMILARITY_YAML = (
    Path(__file__).resolve().parents[2]
    / "model_hub"
    / "system_evals"
    / "function"
    / "embedding_similarity.yaml"
)


def _load_embedding_similarity():
    code = yaml.safe_load(_EMBEDDING_SIMILARITY_YAML.read_text())["config"]["code"]
    namespace: dict = {}
    exec(code, namespace)  # noqa: S102 - trusted repo fixture
    return namespace["evaluate"]


class TestEmbeddingSimilarityUrlGuards:
    def test_private_media_url_is_refused_without_urlopen(self):
        evaluate = _load_embedding_similarity()

        with (
            patch(
                "tfc.utils.ssrf_guard.safe_fetch",
                side_effect=SsrfBlocked("private address blocked"),
            ) as mock_fetch,
            patch("urllib.request.urlopen") as mock_urlopen,
        ):
            result = evaluate(
                None,
                "http://169.254.169.254/latest/img.png",
                "http://169.254.169.254/latest/ref.png",
                None,
                _model_serving_url="http://serving.test",
            )

        assert result["score"] == 0.0
        assert "Embedding error" in result["reason"]
        mock_fetch.assert_called_once()
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["refuse_address"] is storage_endpoint_address
        assert kwargs["max_bytes"] == 50 * 1024 * 1024
        mock_urlopen.assert_not_called()

    def test_oversized_audio_url_is_refused(self):
        evaluate = _load_embedding_similarity()

        with (
            patch(
                "tfc.utils.ssrf_guard.safe_fetch",
                side_effect=BodyTooLarge("body exceeds limit"),
            ) as mock_fetch,
            patch("urllib.request.urlopen") as mock_urlopen,
        ):
            result = evaluate(
                None,
                "https://cdn.example.com/a.wav",
                "https://cdn.example.com/b.wav",
                None,
                _model_serving_url="http://serving.test",
            )

        assert result["score"] == 0.0
        mock_fetch.assert_called_once()
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["max_bytes"] == 100 * 1024 * 1024
        assert kwargs["refuse_address"] is storage_endpoint_address
        mock_urlopen.assert_not_called()

    def test_public_image_url_and_data_uri_succeed(self):
        evaluate = _load_embedding_similarity()
        fake_fetch_resp = SimpleNamespace(status_code=200, content=b"\x89PNGfake")
        fake_embed_resp = MagicMock()
        fake_embed_resp.read.return_value = b'{"embeddings": [[1.0, 0.0]]}'

        with (
            patch(
                "tfc.utils.ssrf_guard.safe_fetch", return_value=fake_fetch_resp
            ) as mock_fetch,
            patch("urllib.request.urlopen", return_value=fake_embed_resp),
        ):
            result = evaluate(
                None,
                "https://cdn.example.com/a.png",
                "data:image/png;base64,AAAA",
                None,
                _model_serving_url="http://serving.test",
            )

        assert result["score"] == pytest.approx(1.0)
        # Only the http(s) URL is fetched; the data URI skips safe_fetch.
        mock_fetch.assert_called_once()
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["refuse_address"] is storage_endpoint_address


class TestBackendScoringUrlGuards:
    """The same downloads, made by the backend, which can reach private hosts."""

    @staticmethod
    def _score(output, expected, client):
        from agentic_eval.core_evals.fi_evals.function.embedding_evals import (
            ServingEmbedder,
            embedding_similarity,
        )

        return embedding_similarity(output, expected, ServingEmbedder(client))

    def test_private_image_url_is_refused_before_serving_is_called(self):
        client = MagicMock()
        with (
            patch(
                "tfc.utils.ssrf_guard.safe_fetch",
                side_effect=SsrfBlocked("private address blocked"),
            ) as mock_fetch,
            pytest.raises(ValueError, match="private address blocked"),
        ):
            self._score(
                "http://169.254.169.254/latest/img.png",
                "http://169.254.169.254/latest/ref.png",
                client,
            )

        mock_fetch.assert_called_once()
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["refuse_address"] is storage_endpoint_address
        assert kwargs["max_bytes"] == 50 * 1024 * 1024
        client.embed_image.assert_not_called()

    def test_oversized_audio_url_is_refused(self):
        client = MagicMock()
        with (
            patch(
                "tfc.utils.ssrf_guard.safe_fetch",
                side_effect=BodyTooLarge("body exceeds limit"),
            ) as mock_fetch,
            pytest.raises(ValueError, match="body exceeds limit"),
        ):
            self._score(
                "https://cdn.example.com/a.wav", "https://cdn.example.com/b.wav", client
            )

        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["refuse_address"] is storage_endpoint_address
        assert kwargs["max_bytes"] == 100 * 1024 * 1024
        client._make_request.assert_not_called()

    def test_serving_gets_the_file_or_the_data_uri_never_the_url(self):
        client = MagicMock()
        client.embed_image.return_value = [1.0, 0.0]
        fetched = SimpleNamespace(status_code=200, content=b"\x89PNGfake")
        with patch(
            "tfc.utils.ssrf_guard.safe_fetch", return_value=fetched
        ) as mock_fetch:
            result = self._score(
                "https://cdn.example.com/a.png", "data:image/png;base64,AAAA", client
            )

        assert result["result"] == pytest.approx(1.0)
        mock_fetch.assert_called_once()
        sent = [call.args[0] for call in client.embed_image.call_args_list]
        assert sent[0].startswith("data:image/jpeg;base64,")
        assert sent[1] == "data:image/png;base64,AAAA"

    @pytest.mark.parametrize(
        "fetch",
        [
            {"side_effect": RuntimeError("no route for /a.png?sig=synthetic")},
            {"return_value": SimpleNamespace(status_code=403, content=b"")},
        ],
        ids=["failed", "refused"],
    )
    def test_a_failed_download_does_not_repeat_the_url(self, fetch):
        url = "https://cdn.example.com/a.png?sig=synthetic"
        with (
            patch("tfc.utils.ssrf_guard.safe_fetch", **fetch),
            pytest.raises(ValueError, match="Failed to fetch media URL") as excinfo,
        ):
            self._score(url, url, MagicMock())

        assert "sig=" not in str(excinfo.value)


class TestServingClientAndClipCaptionGuards:
    def test_serving_client_wires_storage_predicate_and_case_insensitive_caption_urls(
        self,
    ):
        from agentic_eval.core.embeddings.serving_client import ModelServingClient

        client = ModelServingClient.__new__(ModelServingClient)
        fake_resp = SimpleNamespace(
            status_code=200,
            content=b"bytes",
            headers={"Content-Type": "image/png"},
        )
        with (
            patch(
                "tfc.utils.ssrf_guard.safe_fetch", return_value=fake_resp
            ) as mock_fetch,
            patch.object(
                client, "_make_request", return_value={"embeddings": [1.0]}
            ) as mock_req,
        ):
            client.embed_image_text("HTTPS://example.com/pic.png")

        mock_fetch.assert_called_once()
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["refuse_address"] is storage_endpoint_address
        sent_payload = mock_req.call_args.args[1]
        assert "image" in sent_payload
        assert "text" not in sent_payload

        audio_resp = SimpleNamespace(
            status_code=200,
            content=b"RIFF",
            headers={"content-type": "audio/wav"},
        )
        with patch(
            "tfc.utils.ssrf_guard.safe_fetch", return_value=audio_resp
        ) as mock_audio_fetch:
            out = client._process_audio_input("https://example.com/a.wav")

        assert out.startswith("data:audio/wav;base64,")
        audio_kwargs = mock_audio_fetch.call_args.kwargs
        assert audio_kwargs["refuse_address"] is storage_endpoint_address

    def test_clip_preprocessing_refuses_unverified_url_shaped_caption(self):
        from agentic_eval.core.embeddings.embedding_manager import model_manager
        from evaluations.engine.preprocessing import _preprocess_clip

        fake_serving = MagicMock()
        with (
            patch("evaluations.engine.preprocessing.require_serving"),
            patch(
                "evaluations.engine.preprocessing._resolve_image_input_as_data_uri",
                side_effect=lambda v: (
                    "data:image/png;base64,AAAA"
                    if "ok.png" in v
                    else "http://169.254.169.254/caption.png"
                ),
            ),
            patch.object(
                type(model_manager),
                "serving_client",
                new_callable=PropertyMock,
                return_value=fake_serving,
            ),
        ):
            result = _preprocess_clip(
                {
                    "images": ["https://cdn.example.com/ok.png"],
                    "text": ["http://169.254.169.254/caption.png"],
                }
            )

        assert "_image_embeddings" not in result
        fake_serving.embed_image_text.assert_not_called()

    def test_preprocessing_fetch_wires_storage_predicate(self):
        from evaluations.engine import preprocessing

        fake_resp = SimpleNamespace(
            status_code=200,
            content=b"\x89PNG",
            headers={"Content-Type": "image/png"},
        )
        with patch(
            "evaluations.engine.preprocessing.safe_fetch", return_value=fake_resp
        ) as mock_fetch:
            fetched = preprocessing._fetch_url_bytes("HTTPS://example.com/img.png")

        assert fetched == (b"\x89PNG", "image/png")
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs["refuse_address"] is storage_endpoint_address
