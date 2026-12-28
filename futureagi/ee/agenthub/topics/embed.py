"""Embedding lens answers for Topics (CONTRACT C3), tried in order:

1. an optional, locally mounted MiniLM model, then model serving (``serving:<name>``), when it is up;
2. the provider's embedding model named by the ``TOPICS_EMBED_MODEL``
   setting (``provider:<model>``), through an OpenAI-compatible client;
3. ``hash-v1``: a hashing vectorizer of words and word pairs. It is never
   fitted, so its vectors compare across runs; TF-IDF is never used.

Vectors are unit-normalised. Vectors of different embedding models are
never compared: a centroid and a fact are matched only when both name the
same ``embed_model``.
"""

from __future__ import annotations

import hashlib
import os
import threading
from functools import lru_cache
from pathlib import Path

import numpy as np
import structlog

logger = structlog.get_logger(__name__)

# sentence-transformers/all-MiniLM-L6-v2 revision
# 1110a243fdf4706b3f48f1d95db1a4f5529b4d41, Apache-2.0. Operators mount
# the model and tokenizer, workers never download weights during a request.
LOCAL_MODEL = "onnx:minilm-l6-v2:1110a243"
LOCAL_FILES = {
    "model.onnx": "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
}
LOCAL_BATCH = 32
_LOCAL_LOCK = threading.Lock()
HASH_MODEL = "hash-v1"
HASH_FEATURES = 1024
SERVING_PREFIX = "serving:"
SERVING_NAME = "minilm"
PROVIDER_PREFIX = "provider:"
PROVIDER_BATCH = 256
# The least cosine a unit needs to one given group's centre to count as near
# that group; hash vectors are sparser, so their bar is lower.
ASSIGN_MIN_SIM = {HASH_MODEL: 0.30, "*": 0.55}
# How much nearer a unit's topic must be than the next one before it is sorted
# into it by its vector alone (``assign.place``). Measured on six sets of
# answers (three lenses, MiniLM and hash-v1) that Claude Haiku 5.5 sorted into
# 19, 16 and 18 topics: with this lead the nearest topic was the model's in 87 to 97% of
# them, where a cosine of 0.55 (0.30 for hash-v1) gave 54 to 79%.
MIN_LEAD = 0.08
# A lead over the others says nothing about a unit far from all of them.
FAR_SIM = {HASH_MODEL: 0.20, "*": 0.40}


class _Unavailable(Exception):
    """One embedding path can't embed now."""


def _unavailable():
    from ee.agenthub.topics.discover import EmbeddingsUnavailable

    return EmbeddingsUnavailable()


def min_sim_for(embed_model: str) -> float:
    return ASSIGN_MIN_SIM.get(str(embed_model or ""), ASSIGN_MIN_SIM["*"])


def far_for(embed_model: str) -> float:
    """Below this cosine a unit is too far from a centroid to belong to it,
    whatever its lead over the others."""
    return FAR_SIM.get(str(embed_model or ""), FAR_SIM["*"])


def _normalised(raw, count: int) -> np.ndarray:
    vectors = np.asarray(raw, dtype=float)
    if vectors.ndim != 2 or len(vectors) != count or not np.isfinite(vectors).all():
        raise _Unavailable("wrong shape")
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    normalised: np.ndarray = vectors / np.where(norms == 0, 1, norms)
    return normalised


@lru_cache(maxsize=1)
def _local_encoder(directory: str):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    root = Path(directory)
    for filename, expected in LOCAL_FILES.items():
        digest = hashlib.sha256()
        with (root / filename).open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise _Unavailable("MiniLM file mismatch")
    tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
    config = ort.SessionOptions()
    config.intra_op_num_threads = 2
    config.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(root / "model.onnx"),
        sess_options=config,
        providers=["CPUExecutionProvider"],
    )
    return tokenizer, session


def _local(texts: list[str]) -> np.ndarray:
    directory = os.environ.get("TOPICS_LOCAL_MODEL_DIR", "").strip()
    if not directory:
        raise _Unavailable("MiniLM is not mounted")
    # Bound activation memory even if several Temporal activities share
    # the same process. Keep a single inference session across batches.
    with _LOCAL_LOCK:
        tokenizer, session = _local_encoder(directory)
        pooled = []
        for start in range(0, len(texts), LOCAL_BATCH):
            tokens = tokenizer.encode_batch(texts[start : start + LOCAL_BATCH])
            mask = np.asarray([t.attention_mask for t in tokens], dtype=np.int64)
            inputs = {
                "input_ids": np.asarray([t.ids for t in tokens], dtype=np.int64),
                "attention_mask": mask,
                "token_type_ids": np.asarray(
                    [t.type_ids for t in tokens], dtype=np.int64
                ),
            }
            hidden = session.run(["last_hidden_state"], inputs)[0]
            weighted = np.einsum("btd,bt->bd", hidden, mask.astype(np.float32))
            pooled.append(weighted / np.maximum(mask.sum(axis=1, keepdims=True), 1))
        return np.concatenate(pooled, axis=0)


def _serving(texts: list[str]):
    from agentic_eval.core.embeddings.serving_client import serving_available

    if not serving_available():
        raise _Unavailable("serving is down")
    from tracer.queries.eval_clustering import embed_texts as serving_embed

    return serving_embed(texts)


def configured_provider_model() -> str:
    try:
        from django.conf import settings

        return str(getattr(settings, "TOPICS_EMBED_MODEL", "") or "").strip()
    except Exception:  # noqa: BLE001 - settings always load in the app
        return ""


def _provider(texts: list[str], model: str):
    if not model:
        raise _Unavailable("no provider model set")
    from openai import OpenAI

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise _Unavailable("no provider key")
    base_url = os.environ.get("TOPICS_EMBED_BASE_URL") or None
    client = OpenAI(api_key=api_key, base_url=base_url, timeout=30.0, max_retries=1)
    vectors: list[list[float]] = []
    for start in range(0, len(texts), PROVIDER_BATCH):
        response = client.embeddings.create(
            model=model,
            input=texts[start : start + PROVIDER_BATCH],
            encoding_format="float",
        )
        vectors += [list(item.embedding) for item in response.data]
    return vectors


def hash_vectors(texts: list[str]) -> np.ndarray:
    """hash-v1: word and word-pair counts hashed into 1,024 slots."""
    from sklearn.feature_extraction.text import HashingVectorizer

    vectorizer = HashingVectorizer(
        n_features=HASH_FEATURES,
        ngram_range=(1, 2),
        alternate_sign=False,
        norm="l2",
        lowercase=True,
    )
    dense: np.ndarray = vectorizer.transform([str(t or "") for t in texts]).toarray()
    return dense


def _paths(model: str | None, local_only: bool = False):
    """The paths to try, as (embed_model, embed function); one when
    ``model`` pins it."""
    provider_model = configured_provider_model()
    paths = [
        (f"{SERVING_PREFIX}{SERVING_NAME}", _serving),
        (
            f"{PROVIDER_PREFIX}{provider_model}",
            lambda texts: _provider(texts, provider_model),
        ),
        (HASH_MODEL, hash_vectors),
    ]
    if os.environ.get("TOPICS_LOCAL_MODEL_DIR", "").strip():
        paths.insert(0, (LOCAL_MODEL, _local))
    if local_only:
        paths = [item for item in paths if not item[0].startswith(PROVIDER_PREFIX)]
    if model is None:
        return paths
    model = str(model)
    if model == LOCAL_MODEL:
        return [(model, _local)]
    if model.startswith(SERVING_PREFIX):
        return [(model, _serving)]
    if not local_only and model.startswith(PROVIDER_PREFIX):
        pinned = model[len(PROVIDER_PREFIX) :]
        return [(model, lambda texts: _provider(texts, pinned))]
    if model == HASH_MODEL:
        return [(HASH_MODEL, hash_vectors)]
    return []


def embed_texts(
    texts: list[str], *, model: str | None = None, local_only: bool = False
) -> tuple[np.ndarray, str]:
    """``(unit-normalised vectors, embed_model)`` of ``texts``, from the
    first path that works; with ``model``, only that path. Raises
    ``discover.EmbeddingsUnavailable`` when none does."""
    texts = [str(t or "") for t in texts or []]
    if not texts:
        return np.zeros((0, 0)), model or HASH_MODEL
    for embed_model, embed in _paths(model, local_only):
        try:
            return _normalised(embed(texts), len(texts)), embed_model
        except Exception as exc:  # noqa: BLE001 - the next path is tried
            logger.info(
                "topics_embedding_path_unavailable",
                embed_model=embed_model,
                error_type=type(exc).__name__,
            )
    raise _unavailable()
