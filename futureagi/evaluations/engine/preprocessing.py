"""
Input preprocessing for code evals that need external data.

Runs BEFORE the sandbox. Downloads images, computes embeddings,
and passes the results as extra kwargs to the sandbox code.

This allows code evals to work with images/audio without needing
network access or ML models inside the sandbox.
"""

import base64
import json
import os
import subprocess
import threading
from typing import Any

import structlog

from agentic_eval.core.embeddings.serving_client import (
    ServingUnavailableError,
    require_serving,
    serving_base_url,
)
from agentic_eval.core_evals.fi_utils.exceptions import CodeEvalSetupError
from tfc.utils.media_url_redaction import redact_media_error, redact_media_url
from tfc.utils.ssrf_guard import safe_fetch

logger = structlog.get_logger(__name__)

# Eval types that need preprocessing
PREPROCESSORS = {}

# Browser-like UA so public hosts that block default `python-requests/X.X`
# (Wikipedia, many CDNs) return 200 instead of 403.
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

# SVG can carry <script>; dropping the payload here keeps stored-XSS from
# reaching downstream consumers that inline the resulting data: URI.
_REJECTED_CONTENT_TYPES = frozenset({"image/svg+xml"})

_DEFAULT_FID_BATCH_SIZE = 32
_FID_METRICS: dict[str, Any] = {}
_FID_INFERENCE_LOCK = threading.Lock()


def _fetch_url_bytes(url):
    """SSRF-guarded fetch. Returns (bytes, content_type) or None on any failure."""
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped or not stripped.lower().startswith(("http://", "https://")):
        return None
    from agentic_eval.core.utils.functions import media_refuse_address

    try:
        response = safe_fetch(
            stripped,
            method="GET",
            headers={"User-Agent": _BROWSER_UA},
            refuse_address=media_refuse_address(stripped),
        )
        if response.status_code != 200:
            logger.warning(
                "image_preprocess_bad_status",
                status=response.status_code,
                url=redact_media_url(stripped),
            )
            return None
        ct = (
            (response.headers.get("Content-Type", "") or "")
            .split(";")[0]
            .strip()
            .lower()
        )
        if ct in _REJECTED_CONTENT_TYPES:
            logger.warning(
                "image_preprocess_rejected_content_type",
                content_type=ct,
                url=redact_media_url(stripped),
            )
            return None
        return response.content, ct or "application/octet-stream"
    except Exception as e:
        logger.warning(
            "image_preprocess_fetch_failed",
            url=redact_media_url(stripped),
            error=redact_media_error(e, raw_url=stripped),
        )
        return None


def _resolve_image_input(value, *, organization_id=None):
    """Give the image sandbox bare base64. Failed reads never become file paths."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if stripped.lower().startswith("data:"):
        header, _, payload = stripped.partition(",")
        mime = header[5:].split(";", 1)[0].lower()
        if (
            not (mime.startswith("image/") and header.lower().endswith(";base64"))
            or mime in _REJECTED_CONTENT_TYPES
        ):
            return value
        # Keep failures nonempty so playground validation doesn't turn an
        # unreadable image into a missing field before the body can report it.
        payload = "".join(payload.split())
        try:
            base64.b64decode(payload, validate=True)
        except ValueError:
            return value
        return payload or value
    if not stripped.lower().startswith(("http://", "https://")):
        return value

    from agentic_eval.core.utils.functions import read_media_url
    from tfc.utils.storage import names_own_storage

    if names_own_storage(stripped):
        try:
            data, mime = read_media_url(
                stripped, organization_id, headers={"User-Agent": _BROWSER_UA}
            )
        except Exception as exc:  # noqa: BLE001 - storage clients vary; never retry a refused read over HTTP
            logger.warning("image_storage_read_failed", error_type=type(exc).__name__)
            return value
        if mime.split(";", 1)[0].strip().lower() in _REJECTED_CONTENT_TYPES:
            return value
    else:
        fetched = _fetch_url_bytes(stripped)
        if fetched is None:
            return value
        data, _ = fetched
    return base64.b64encode(data).decode("ascii") if data else value


def _resolve_image_input_as_data_uri(value):
    """Data-URI form for downstream consumers (e.g. the serving service)
    that handle ``data:image/...;base64,...`` natively but do NOT have to
    perform their own URL fetch.

    Pre-resolving in the API layer (which has SSRF + UA guards) means the
    serving service stays network-free for happy-path traffic. URL fallback
    only kicks in if our fetch fails — last resort.
    """
    if value is None or value == "" or not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return value
    if stripped.startswith("data:"):
        return stripped
    if not stripped.startswith(("http://", "https://")):
        return value
    fetched = _fetch_url_bytes(stripped)
    if fetched is None:
        return value
    data, mime = fetched
    # Force an image/ MIME so consumers' `startswith("data:image")` branch
    # fires. PIL sniffs bytes itself; the label is for routing only.
    if not mime.startswith("image/"):
        mime = "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _resolve_fid_input(value):
    """Resolve every URL inside a FID image-list input.

    Accepts a JSON-encoded list, a Python list, or a single value (URL,
    data URI, or PIL Image). Returns a list (JSON-encoded if input was a
    JSON string) where every URL has been pre-fetched to a data URI.
    Failed fetches fall through as the original string so downstream code
    has a last-resort attempt.
    """
    was_json_string = False
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            value = parsed
            was_json_string = True
        except (json.JSONDecodeError, ValueError):
            value = [value]
    elif not isinstance(value, list):
        value = [value]

    resolved = []
    for item in value:
        if isinstance(item, str):
            res = _resolve_image_input_as_data_uri(item)
            if isinstance(res, str) and res.strip().lower().startswith(
                ("http://", "https://")
            ):
                raise ValueError(
                    "Refused to forward unverified external image URL to model serving"
                )
            resolved.append(res)
        else:
            resolved.append(item)
    if was_json_string:
        return json.dumps(resolved)
    return resolved


def _fid_batch_size():
    """Return the configured FID batch size, falling back to a safe default."""
    configured = os.getenv("FID_BATCH_SIZE")
    if configured is None:
        return _DEFAULT_FID_BATCH_SIZE
    try:
        batch_size = int(configured)
    except ValueError:
        logger.warning(
            "fid_invalid_batch_size",
            value=configured,
            default=_DEFAULT_FID_BATCH_SIZE,
        )
        return _DEFAULT_FID_BATCH_SIZE
    if batch_size < 1:
        logger.warning(
            "fid_invalid_batch_size",
            value=configured,
            default=_DEFAULT_FID_BATCH_SIZE,
        )
        return _DEFAULT_FID_BATCH_SIZE
    return batch_size


def _get_fid_metric(FrechetInceptionDistance, device):
    """Reuse one FID feature extractor per concrete device."""
    metric = _FID_METRICS.get(device)
    if metric is None:
        metric = FrechetInceptionDistance(feature=2048).to(device)
        _FID_METRICS[device] = metric
    return metric


def _fid_device(torch):
    """Return a stable cache key and placement target for the active device."""
    if not torch.cuda.is_available():
        return "cpu"
    return f"cuda:{torch.cuda.current_device()}"


def _update_fid_in_batches(
    metric, images, real, batch_size, device, torch, image_to_tensor
):
    """Update a FID metric with batched CPU preprocessing and device transfers."""
    update_count = 0
    for start in range(0, len(images), batch_size):
        tensors = [
            image_to_tensor(image) for image in images[start : start + batch_size]
        ]
        batch = torch.cat(tensors, dim=0).to(device)
        metric.update(batch, real=real)
        update_count += 1
    return update_count


def register_preprocessor(eval_name):
    """Decorator to register a preprocessor for an eval type."""

    def decorator(func):
        PREPROCESSORS[eval_name] = func
        return func

    return decorator


def preprocess_inputs(eval_name, inputs, *, organization_id=None, evaluator=None):
    """
    Run preprocessing for a specific eval if a preprocessor is registered.
    Returns the inputs dict with any additional computed fields.
    """
    preprocessor = PREPROCESSORS.get(eval_name)
    if not preprocessor and evaluator is not None:
        from evaluations.engine.instance import copied_builtin_name

        preprocessor = PREPROCESSORS.get(copied_builtin_name(evaluator))
    if not preprocessor:
        return inputs

    try:
        # Never authorize a storage read with an id from mapped eval inputs.
        if preprocessor in (
            _preprocess_image_properties,
            _preprocess_image_pair,
            _preprocess_dead_air_detection,
            _preprocess_audio_signal_metrics,
        ):
            return preprocessor(inputs, organization_id=organization_id)
        return preprocessor(inputs)
    except (ServingUnavailableError, CodeEvalSetupError):
        # Fail the eval with the reason, not a score computed without data.
        raise
    except Exception as e:
        logger.warning(
            "eval_preprocessing_failed",
            eval_name=eval_name,
            error=redact_media_error(e),
        )
        return inputs


@register_preprocessor("embedding_similarity")
@register_preprocessor("semantic_list_contains")
def _preprocess_serving_embeddings(inputs):
    """Evals whose code calls model serving directly.

    Fails fast when serving is not running, instead of letting the eval time
    out on it, and hands the code the configured ``MODEL_SERVING_URL`` in place
    of its built-in ``http://serving:8080``.

    Where serving is does not matter here: ``CustomCodeEval`` scores the two
    built-in evals in the backend, and refuses a user's own code that calls
    serving on an address the sandbox may not connect to. A user's eval of the
    same name that never calls serving runs as usual.
    """
    require_serving()
    inputs["_model_serving_url"] = serving_base_url()
    return inputs


@register_preprocessor("clip_score")
def _preprocess_clip(inputs):
    """
    Pre-compute CLIP embeddings for images and text.

    Converts image URLs → image embeddings and text → text embeddings
    using the serving client, then passes vectors to the sandbox.
    """
    from agentic_eval.core.embeddings.embedding_manager import model_manager

    images = inputs.get("images", "")
    text = inputs.get("text", "")

    if not images or not text:
        return inputs

    require_serving()

    try:
        # Parse image inputs
        if isinstance(images, str):
            try:
                parsed = json.loads(images)
                image_list = parsed if isinstance(parsed, list) else [images]
            except json.JSONDecodeError:
                image_list = [images]
        elif isinstance(images, list):
            image_list = images
        else:
            image_list = [images]

        # Parse text inputs
        if isinstance(text, str):
            try:
                parsed = json.loads(text)
                text_list = parsed if isinstance(parsed, list) else [text]
            except json.JSONDecodeError:
                text_list = [text]
        elif isinstance(text, list):
            text_list = text
        else:
            text_list = [str(text)]

        # Match lengths
        if len(text_list) == 1 and len(image_list) > 1:
            text_list = text_list * len(image_list)

        # Resolve URLs to data URIs server-side (with SSRF guard + UA) so
        # the serving service decodes base64 locally instead of doing its
        # own outbound HTTP. Never forward an unresolved http(s):// URL to
        # model serving — if safe_fetch refused or failed to download it,
        # abort preprocessing rather than letting serving fetch it unguarded.
        resolved_images = []
        for img in image_list:
            resolved = _resolve_image_input_as_data_uri(img)
            if isinstance(resolved, str) and resolved.strip().lower().startswith(
                ("http://", "https://")
            ):
                raise ValueError(
                    "Refused to forward unverified external image URL to model serving"
                )
            resolved_images.append(resolved)
        image_list = resolved_images

        resolved_texts = []
        for txt in text_list:
            if isinstance(txt, str) and txt.strip().lower().startswith(
                ("http://", "https://")
            ):
                resolved_txt = _resolve_image_input_as_data_uri(txt)
                if isinstance(
                    resolved_txt, str
                ) and resolved_txt.strip().lower().startswith(("http://", "https://")):
                    raise ValueError(
                        "Refused to forward unverified external URL to model serving"
                    )
                resolved_texts.append(resolved_txt)
            else:
                resolved_texts.append(txt)
        text_list = resolved_texts

        # Both image and text go through the unified CLIP model
        # (`image_text_embedding` = openai/clip-vit-base-patch32). No
        # fallbacks: if image_text fails, refuse to silently substitute
        # a different embedding model — that produces noise cosine.
        serving_client = model_manager.serving_client
        image_embeddings = [serving_client.embed_image_text(img) for img in image_list]
        text_embeddings = [serving_client.embed_image_text(txt) for txt in text_list]

        inputs["_image_embeddings"] = image_embeddings
        inputs["_text_embeddings"] = text_embeddings

        logger.info(
            f"CLIP preprocessing: {len(image_embeddings)} images, {len(text_embeddings)} texts"
        )

    except Exception as e:
        # Surface preprocessing failures instead of silently swallowing:
        # the eval body will see no embeddings and return its standard
        # "preprocessing required" error, which is the right UX.
        logger.warning(
            "clip_preprocessing_failed",
            error=redact_media_error(e),
        )

    return inputs


@register_preprocessor("fid_score")
def _preprocess_fid(inputs):
    """
    Pre-compute Inception features for FID.

    Downloads images and extracts Inception v3 features (2048-dim vectors),
    then passes them to the sandbox for Fréchet distance computation.
    """
    real_images = inputs.get("real_images", "")
    fake_images = inputs.get("fake_images", "")

    if not real_images or not fake_images:
        return inputs

    try:
        import torch
        from torchmetrics.image.fid import FrechetInceptionDistance

        from agentic_eval.core_evals.fi_evals.function.functions import (
            _parse_image_list,
            _pil_to_uint8_tensor,
        )

        # Pre-resolve URL inputs to data URIs (SSRF-guarded fetch). Keeps
        # FID's downstream `_parse_image_list` → `open_image_from_url` from
        # being able to reach private / metadata hosts via user input.
        real_images = _resolve_fid_input(real_images)
        fake_images = _resolve_fid_input(fake_images)

        # Parse images
        real_pil = _parse_image_list(real_images)
        fake_pil = _parse_image_list(fake_images)

        if len(real_pil) < 2 or len(fake_pil) < 2:
            inputs["_fid_error"] = (
                f"FID requires at least 2 images per set (got {len(real_pil)} real, {len(fake_pil)} fake)"
            )
            return inputs

        device = _fid_device(torch)

        # The metric owns mutable running statistics, so serialize each complete
        # calculation while reusing its Inception feature extractor.
        with _FID_INFERENCE_LOCK:
            fid_metric = _get_fid_metric(FrechetInceptionDistance, device)
            fid_metric.reset()
            try:
                with torch.inference_mode():
                    batch_size = _fid_batch_size()
                    real_updates = _update_fid_in_batches(
                        fid_metric,
                        real_pil,
                        real=True,
                        batch_size=batch_size,
                        device=device,
                        torch=torch,
                        image_to_tensor=_pil_to_uint8_tensor,
                    )
                    fake_updates = _update_fid_in_batches(
                        fid_metric,
                        fake_pil,
                        real=False,
                        batch_size=batch_size,
                        device=device,
                        torch=torch,
                        image_to_tensor=_pil_to_uint8_tensor,
                    )
                    score = float(fid_metric.compute().detach().cpu())
            finally:
                fid_metric.reset()

        # Pass pre-computed score as a feature
        inputs["_fid_precomputed_score"] = score
        inputs["_real_features"] = [[1.0]]  # Placeholder — score already computed
        inputs["_fake_features"] = [[1.0]]

        logger.info(
            "fid_preprocessing_done",
            real_images=len(real_pil),
            fake_images=len(fake_pil),
            batched_updates=real_updates + fake_updates,
            score=round(score, 3),
        )

    except ImportError as e:
        logger.warning(f"FID preprocessing requires torch/torchmetrics: {e}")
    except Exception as e:
        logger.warning(
            "fid_preprocessing_failed",
            error=redact_media_error(e),
        )

    return inputs


@register_preprocessor("image_properties")
def _preprocess_image_properties(inputs, *, organization_id=None):
    inputs["text"] = _resolve_image_input(
        inputs.get("text"), organization_id=organization_id
    )
    return inputs


@register_preprocessor("psnr")
@register_preprocessor("ssim")
def _preprocess_image_pair(inputs, *, organization_id=None):
    for key in ("output", "expected"):
        inputs[key] = _resolve_image_input(
            inputs.get(key), organization_id=organization_id
        )
    return inputs


def _audio_for_analysis(inputs, error_key, organization_id):
    """Load unpadded audio, checking the optional dependency before fetching it."""
    from tfc.utils.lazy_extras import load_extra

    audio_value = inputs.get("input_audio")
    if audio_value is None or audio_value == "":
        inputs[error_key] = "Missing input_audio"
        return None

    try:
        from tfc.utils.storage import (
            UPLOAD_BUCKET_NAME,
            OwnStorageAudioRefused,
            _ownerless_upload_key,
            audio_bytes_from_url_or_base64,
            is_unowned_recording_key,
            names_own_storage,
        )
        from tfc.utils.storage_client import extract_object_key

        librosa = load_extra("librosa", "audio")
        loader_kwargs: dict = {"min_duration_seconds": None, "pad_silence": False}
        url = audio_value.get("url") if isinstance(audio_value, dict) else audio_value
        if isinstance(url, str) and names_own_storage(url.strip()):
            key = extract_object_key(url.strip(), UPLOAD_BUCKET_NAME) or ""
            # The loader treats an absent reader as unrestricted. Only legacy
            # uploads and provider recordings with no owner may use that mode.
            if not _ownerless_upload_key(key) and not is_unowned_recording_key(key):
                if organization_id is None:
                    raise OwnStorageAudioRefused("Audio requires an organization")
                loader_kwargs["organization_id"] = organization_id
        return librosa, audio_bytes_from_url_or_base64(audio_value, **loader_kwargs)
    except ImportError as exc:
        raise CodeEvalSetupError(
            "This installation lacks the audio extra. Install it to run audio analysis."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - storage and decoder boundary; redact the URL and fail the eval
        reason = redact_media_error(exc, raw_url=audio_value)
        logger.warning("audio_preprocess_load_failed", error=reason)
        inputs[error_key] = f"Could not load audio: {reason}"
        return None


@register_preprocessor("dead_air_detection")
def _preprocess_dead_air_detection(inputs, *, organization_id=None):
    """Compute silence statistics on the backend so the sandbox stays audio-free.

    librosa is optional on the backend and not in the sandbox allowlist, and
    the sandbox has no network access — so we resolve the audio URL here,
    decode with librosa, and pass the derived numbers to the sandbox as
    ``_dead_air_*`` kwargs.

    `pad_silence=False` is critical here: the canonical loader will otherwise
    pad short clips with synthetic silence to meet the STT min-duration, which
    would inflate the dead-air metric we're trying to measure.
    """
    import io

    recording = _audio_for_analysis(inputs, "_dead_air_error", organization_id)
    if recording is None:
        return inputs
    librosa, audio_bytes = recording

    try:
        silence_threshold = float(inputs.get("silence_threshold", 0.01))
    except (TypeError, ValueError):
        silence_threshold = 0.01

    try:
        y, sr = librosa.load(io.BytesIO(audio_bytes), sr=None)
    except Exception as e:
        # Raw uploads and own-bucket recordings aren't always readable by
        # libsndfile. A PCM retry avoids adding an MP3 encoder delay.
        from evaluations.engine.dead_air_audio import RecordingDecodeError, aac_to_wav
        from tfc.utils.media_tools import MediaToolUnavailable

        try:
            y, sr = librosa.load(io.BytesIO(aac_to_wav(audio_bytes)), sr=None)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as retry:
            reason = str(e)
            if isinstance(retry, MediaToolUnavailable):
                reason = f"{reason} {retry}"
            elif isinstance(retry, RecordingDecodeError):
                reason = str(retry)
            logger.warning("dead_air_preprocess_decode_failed", error=reason)
            inputs["_dead_air_error"] = f"Could not decode audio: {reason}"
            return inputs

    duration = float(librosa.get_duration(y=y, sr=sr))
    if duration <= 0:
        inputs["_dead_air_error"] = "Audio has zero duration"
        return inputs

    frame_length = max(1, int(0.1 * sr))
    hop_length = max(1, frame_length // 2)
    rms = librosa.feature.rms(y=y, frame_length=frame_length, hop_length=hop_length)[0]

    silent_frames = rms < silence_threshold
    total_frames = len(rms)
    dead_air_duration = float(silent_frames.sum()) * (hop_length / sr)
    dead_air_percentage = (dead_air_duration / duration) * 100.0

    gaps_ms = []
    in_gap = False
    gap_start = 0
    for i, is_silent in enumerate(silent_frames):
        if is_silent and not in_gap:
            in_gap = True
            gap_start = i
        elif not is_silent and in_gap:
            in_gap = False
            gaps_ms.append((i - gap_start) * (hop_length / sr) * 1000.0)
    if in_gap:
        gaps_ms.append((total_frames - gap_start) * (hop_length / sr) * 1000.0)
    max_gap_ms = float(max(gaps_ms)) if gaps_ms else 0.0

    inputs["_dead_air_percentage"] = float(dead_air_percentage)
    inputs["_dead_air_max_gap_ms"] = max_gap_ms
    inputs["_dead_air_duration_sec"] = duration
    inputs["_dead_air_silence_threshold"] = silence_threshold

    logger.info(
        "dead_air_preprocessed",
        duration_sec=round(duration, 2),
        dead_air_pct=round(dead_air_percentage, 2),
        max_gap_ms=round(max_gap_ms, 0),
    )
    return inputs


@register_preprocessor("audio_signal_metrics")
def _preprocess_audio_signal_metrics(inputs, *, organization_id=None):
    recording = _audio_for_analysis(inputs, "_audio_metrics_error", organization_id)
    if recording is None:
        return inputs
    _, audio_bytes = recording

    try:
        from evaluations.engine.audio_metrics import analyze_audio

        metrics = analyze_audio(audio_bytes)
    except (ValueError, RuntimeError, EOFError, OSError) as exc:
        logger.warning(
            "audio_metrics_preprocess_analysis_failed", error=str(exc), exc_info=True
        )
        inputs["_audio_metrics_error"] = f"Could not analyse audio: {exc}"
        return inputs

    inputs["_audio_average_pitch_hz"] = metrics.average_pitch_hz
    inputs["_audio_estimated_snr_db"] = metrics.estimated_snr_db
    return inputs


@register_preprocessor("meteor_score")
def _preprocess_meteor(inputs):
    """Compute METEOR via NLTK on the backend, inject the score as a kwarg.

    Sandbox doesn't have WordNet (and we don't want to bake ~30MB into the
    image just for one eval). Backend has it; run the heavy lifting here
    and let the eval body stay a thin reader of ``_meteor_precomputed_score``.
    """
    reference = str(inputs.get("reference", "") or "").strip()
    hypothesis = str(inputs.get("hypothesis", "") or "").strip()
    if not reference and not hypothesis:
        inputs["_meteor_precomputed_score"] = 1.0
        return inputs
    if not reference or not hypothesis:
        inputs["_meteor_error"] = "Missing reference or hypothesis"
        return inputs
    ref_tokens = reference.lower().split()
    hyp_tokens = hypothesis.lower().split()
    if not ref_tokens or not hyp_tokens:
        inputs["_meteor_error"] = "Empty tokens after split"
        return inputs
    try:
        from nltk.translate.meteor_score import meteor_score as _meteor

        from tfc.utils.nltk_data import ensure_nltk_data

        ensure_nltk_data("wordnet")
        inputs["_meteor_precomputed_score"] = float(_meteor([ref_tokens], hyp_tokens))
    except LookupError as e:
        # WordNet missing on the backend image. Tell the eval body exactly
        # what is missing — beats a silent zero score.
        logger.warning("meteor_preprocess_corpora_missing", error=str(e))
        inputs["_meteor_error"] = (
            "METEOR requires NLTK WordNet on the backend image. "
            "bin/install_nltk_data.py installs it (corpora/wordnet)."
        )
    except Exception as e:
        logger.warning("meteor_preprocess_failed", error=str(e))
        inputs["_meteor_error"] = f"METEOR error: {e}"
    return inputs
