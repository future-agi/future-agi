"""Embedding Similarity and Semantic List Contains, scored in the backend.

The stored code of both built-in evals POSTs to model serving, which the code
sandbox cannot reach: a run has no network by default, and the executor's
egress policy refuses private and cluster addresses when it has one. The
backend can reach it, so ``CustomCodeEval`` scores these two here instead of
sending their code to the sandbox (``score_builtin``). The stored templates
stay as they are, so no eval task sees a changed definition.

The scoring below is that code (``model_hub/system_evals/function``), ported
line for line, with each HTTP call replaced by an ``Embedder``.
``ServingEmbedder`` sends serving the same requests from the backend process.

One deliberate difference: where that code returned 0.0 on an embedding
failure, these raise ``EmbeddingError``, so the eval ends as an ERROR that
carries the reason. Malformed successful responses are embedding failures too;
validation preserves the scoring contract only for well-formed vectors. A list
comparison too large for this shared process ends the same way.
"""

from __future__ import annotations

import base64
import json
import math
import re
import time
from typing import Any, Protocol

from agentic_eval.core.embeddings.serving_client import ServingUnavailableError
from agentic_eval.core.embeddings.validation import validate_embedding_batch

_URL = re.compile(r"https?://")
_AUDIO_URL = re.compile(r"\.(mp3|wav|ogg|m4a|flac|aac)(\?|$)", re.I)
_IMAGE_URL = re.compile(r"\.(png|jpg|jpeg|gif|webp|svg|bmp|tiff)(\?|$)", re.I)
_SENTENCE_BREAKS = re.compile(r"[.!?\n]+")

# How the stored code downloads an image or audio URL.
_DOWNLOAD_HEADERS = {"User-Agent": "FutureAGI-Eval/1.0"}
_DOWNLOAD_TIMEOUT_SECONDS = 15
_DOWNLOAD_TOTAL_TIMEOUT_SECONDS = 30
_MAX_IMAGE_BYTES = 50 * 1024 * 1024
_MAX_AUDIO_BYTES = 100 * 1024 * 1024
# The stored code's timeout for serving's audio endpoint. The executor also
# ends a whole run after 30 seconds; in the backend nothing else bounds the
# request, and ModelServingClient.embed_audio allows 3,000,000 seconds.
_AUDIO_EMBED_TIMEOUT_SECONDS = 60
# The executor bounds a run's memory and time; here a very long output would
# take both from the process it shares with other runs. Semantic List Contains
# embeds at most this many sentences and phrases, and compares them for at most
# the executor's 30 seconds.
_MAX_TEXTS = 5000
_COMPARE_TIMEOUT_SECONDS = 30

# The inputs the two evals read.
_INPUT_KEYS = ("output", "expected", "similarity_threshold", "match_all")


class Embedder(Protocol):
    def texts(self, texts: list[str]) -> list[list[float]]: ...

    def image(self, url: str) -> list[float]: ...

    def audio(self, url: str) -> list[float]: ...


class EmbeddingError(ValueError):
    """An embedding call failed. A ValueError, so eval error handling shows
    this reason instead of a generic failure."""


class ServingEmbedder:
    """Model serving, called from the backend with the requests the stored
    code sends: one ``/embed`` batch for all texts, and for an image or audio
    a data URI, the value itself or the file downloaded from its URL."""

    def __init__(self, client=None):
        self._client = client

    def _serving(self):
        if self._client is None:
            from agentic_eval.core.embeddings import serving_client

            self._client = serving_client.get_serving_client()
        return self._client

    def texts(self, texts):
        return self._serving().embed_text_batch(list(texts))

    def image(self, url):
        return self._serving().embed_image(
            _as_data_uri(url, "image/jpeg", _MAX_IMAGE_BYTES)
        )

    def audio(self, url):
        # embed_audio's request, with a bounded timeout. The client's other
        # callers keep embed_audio as it is.
        response = self._serving()._make_request(
            "/embed/audio",
            {
                "audio": _as_data_uri(url, "audio/wav", _MAX_AUDIO_BYTES),
                "input_type": "audio",
            },
            timeout=_AUDIO_EMBED_TIMEOUT_SECONDS,
        )
        return response["embeddings"]


def _as_data_uri(value: str, mime: str, max_bytes: int) -> str:
    """A data URI as it is, else the file behind the URL. Downloads go through
    the SSRF guard: the URL is user input, and the backend, unlike the sandbox,
    can reach private addresses."""
    url = value.strip()
    if url.lower().startswith("data:"):
        return url
    from agentic_eval.core.utils.functions import media_refuse_address
    from tfc.utils.ssrf_guard import safe_fetch

    # The reasons below leave the URL out: a signed one is a credential.
    try:
        response = safe_fetch(
            url,
            method="GET",
            headers=_DOWNLOAD_HEADERS,
            timeout=_DOWNLOAD_TIMEOUT_SECONDS,
            total_timeout=_DOWNLOAD_TOTAL_TIMEOUT_SECONDS,
            max_bytes=max_bytes,
            refuse_address=media_refuse_address(url),
        )
    except ValueError:
        raise  # The guard's own refusal, which names the host at most.
    except Exception as e:  # noqa: BLE001 - external download; raised again without the address
        raise ValueError(f"Failed to fetch media URL ({type(e).__name__})") from None
    if not 200 <= response.status_code < 300:
        raise ValueError(f"Failed to fetch media URL (HTTP {response.status_code})")
    return f"data:{mime};base64,{base64.b64encode(response.content).decode()}"


def _failure_reason(error: Exception) -> str:
    """Why embedding failed, without model serving's address: the HTTP client's
    errors (OSErrors, or a RuntimeError from ModelServingClient) name it."""
    if isinstance(error, OSError | RuntimeError):
        return "the model server did not answer the request"
    return str(error)


def cosine(a, b) -> float:
    """Cosine similarity, 0.0 when either vector is all zeros."""
    validate_embedding_batch([a, b], 2)
    return _cosine(a, b)


def _cosine(a, b) -> float:
    # Vectors of two modalities come from two models and may differ in length;
    # like the stored code, the dot product then covers the shared dimensions.
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


def _modality(value: str) -> str:
    """The modality to embed a value in: audio or image for a data URI of that
    type or a URL with that kind of file extension, else text."""
    s = str(value).strip() if value else ""
    lower = s.lower()
    is_url = _URL.match(s)
    if lower.startswith("data:audio/") or (is_url and _AUDIO_URL.search(s)):
        return "audio"
    if lower.startswith("data:image/") or (is_url and _IMAGE_URL.search(s)):
        return "image"
    return "text"


def _embed(embedder: Embedder, modality: str, value: str) -> list[float]:
    if modality == "image":
        return embedder.image(value)
    if modality == "audio":
        return embedder.audio(value)
    embeddings = embedder.texts([value])
    validate_embedding_batch(embeddings, 1)
    return embeddings[0]


def _result(score: float, reason: str) -> dict[str, Any]:
    return {"result": score, "reason": reason}


def score_builtin(
    name: str, inputs: dict[str, Any], embedder: Embedder | None = None
) -> dict:
    """Score the built-in eval ``name`` on the inputs its stored code would get.

    The sandbox receives inputs as JSON, so they are read back the same way
    here: a value scores the same as text wherever the eval runs.
    """
    present = {key: inputs[key] for key in _INPUT_KEYS if key in inputs}
    values = json.loads(json.dumps(present, default=str))
    embedder = embedder or ServingEmbedder()
    output, expected = values.get("output"), values.get("expected")
    if name == "semantic_list_contains":
        return semantic_list_contains(
            output,
            expected,
            embedder,
            similarity_threshold=values.get("similarity_threshold", 0.5),
            match_all=values.get("match_all", False),
        )
    return embedding_similarity(output, expected, embedder)


def embedding_similarity(output: Any, expected: Any, embedder: Embedder) -> dict:
    """Cosine similarity of the output's and the expected value's embeddings.

    Each side is embedded in its own modality: an image or audio (a data URI
    or a URL) as that media, anything else as text. The score is the
    similarity clamped to [0, 1] and rounded to 4 places.
    """
    if output is None or expected is None:
        return _result(0.0, "Missing output or expected value")
    if isinstance(output, str) and not output.strip():
        return _result(0.0, "Empty output")
    if isinstance(expected, str) and not expected.strip():
        return _result(0.0, "Empty expected value")

    generated, reference = str(output), str(expected)
    gen_type, ref_type = _modality(generated), _modality(reference)
    try:
        if gen_type == "text" and ref_type == "text":
            # One batch, as the stored code sends it.
            embeddings = embedder.texts([generated, reference])
            validate_embedding_batch(embeddings, 2)
            emb_a, emb_b = embeddings[0], embeddings[1]
        else:
            emb_a = _embed(embedder, gen_type, generated)
            emb_b = _embed(embedder, ref_type, reference)
        if gen_type == ref_type:
            similarity = cosine(emb_a, emb_b)
        else:
            validate_embedding_batch([emb_a], 1)
            validate_embedding_batch([emb_b], 1)
            similarity = _cosine(emb_a, emb_b)
    except ServingUnavailableError:
        raise
    except Exception as e:
        raise EmbeddingError(
            f"Embedding error ({gen_type}/{ref_type}): {_failure_reason(e)}"
        ) from e

    modality = gen_type if gen_type == ref_type else f"{gen_type}-vs-{ref_type}"
    return _result(
        float(round(max(0.0, min(1.0, similarity)), 4)),
        f"Cosine similarity ({modality}): {similarity:.4f}",
    )


def _expected_phrases(expected: Any) -> list[str]:
    """A JSON value (a list, or one phrase), else a comma-separated string."""
    value = expected if expected is not None else ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:  # json.JSONDecodeError is one
            value = [s.strip() for s in value.split(",") if s.strip()]
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list | tuple):
        value = [value]
    return [str(p).strip() for p in value]


def semantic_list_contains(
    output: Any,
    expected: Any,
    embedder: Embedder,
    similarity_threshold: Any = 0.5,
    match_all: Any = False,
) -> dict:
    """The share of expected phrases the output contains, or with
    ``match_all`` 1.0 only when it contains every one.

    A phrase is contained when it is a case-insensitive substring of the
    output, or when its embedding's cosine similarity with the best-matching
    sentence of the output reaches ``similarity_threshold``.
    """
    threshold = float(similarity_threshold)
    require_all = bool(match_all)

    generated = str(output) if output is not None else ""
    phrases = _expected_phrases(expected)
    if not phrases:
        return _result(0.0, "No expected phrases provided")
    if not generated.strip():
        return _result(0.0, "No output text to evaluate")

    # One embedding of a whole paragraph scores low against a single word, so
    # each phrase is compared with each sentence and keeps the best.
    sentences = [s.strip() for s in _SENTENCE_BREAKS.split(generated) if s.strip()]
    if not sentences:
        sentences = [generated]
    if len(sentences) + len(phrases) > _MAX_TEXTS:
        raise EmbeddingError(
            f"Too much text to compare: {len(sentences)} sentences and "
            f"{len(phrases)} phrases, at most {_MAX_TEXTS} together"
        )

    try:
        embeddings = embedder.texts(sentences + phrases)
        # Validate even vectors skipped by substring matches or best-match scoring.
        validate_embedding_batch(embeddings, len(sentences) + len(phrases))
        sentence_embeddings = embeddings[: len(sentences)]
        phrase_embeddings = embeddings[len(sentences) :]
    except ServingUnavailableError:
        raise
    except Exception as e:
        raise EmbeddingError(f"Embedding service error: {_failure_reason(e)}") from e

    generated_lower = generated.lower()
    matches = []
    similarities = {}
    deadline = time.monotonic() + _COMPARE_TIMEOUT_SECONDS
    for i, phrase in enumerate(phrases):
        if phrase.lower() in generated_lower:
            similarities[phrase] = 1.0
            matches.append(True)
            continue
        if time.monotonic() > deadline:
            raise EmbeddingError(
                f"Comparing {len(sentences)} sentences with {len(phrases)} phrases "
                f"took more than {_COMPARE_TIMEOUT_SECONDS} seconds"
            )
        # The batch is validated above, so not once more for every pair.
        best = max(_cosine(se, phrase_embeddings[i]) for se in sentence_embeddings)
        similarities[phrase] = round(best, 4)
        matches.append(best >= threshold)

    matched_count = sum(matches)
    total = len(matches)
    if require_all:
        score = 1.0 if total > 0 and matched_count == total else 0.0
    else:
        score = matched_count / total if total > 0 else 0.0

    details = "; ".join(f"'{k}': {v}" for k, v in similarities.items())
    mode = "all phrases required" if require_all else "partial matches allowed"
    reason = (
        f"Matched {matched_count}/{total} phrases (threshold={threshold}; {mode}). "
        f"{details}."
    )
    return _result(float(round(score, 4)), reason)
