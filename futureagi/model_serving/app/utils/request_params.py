"""What a request may choose when it asks for a model by name.

Kept free of ML imports so the rules are testable on their own.
"""

import hashlib
import json
import os
import re
from collections.abc import Mapping
from typing import Any

# Constructor arguments a request may pass, per model. Other models take none.
REQUEST_PARAMS: dict[str, frozenset[str]] = {
    "openai": frozenset({"model", "api_key"}),
    "huggingface": frozenset({"model", "api_key"}),
}

# The arguments that make an instance different from another one of the same
# model. The Hugging Face wrapper does not use the key, so it does not count.
_INSTANCE_PARAMS: dict[str, tuple[str, ...]] = {
    "openai": ("model", "api_key"),
    "huggingface": ("model",),
}

# How many instances built from request arguments stay loaded at once.
MAX_REQUEST_INSTANCES = max(1, int(os.getenv("MODEL_SERVING_MAX_REQUEST_MODELS", "4")))

# Bytes a request-named Hub model may download (see loaded_file_sizes).
MAX_MODEL_BYTES = int(os.getenv("MODEL_SERVING_MAX_MODEL_BYTES", str(2 * 1024**3)))

# A Hugging Face Hub model id: `name` or `owner/name`, never a path.
_HUB_MODEL_ID = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,95})(?:/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,95}))?"
)


class RequestParamsError(ValueError):
    """The request asked for a model with arguments it may not set."""


def check_request_params(model_name: str, params: Mapping[str, Any]) -> None:
    unexpected = sorted(set(params) - REQUEST_PARAMS.get(model_name, frozenset()))
    if unexpected:
        raise RequestParamsError(
            f"Model '{model_name}' does not accept: {', '.join(unexpected)}"
        )


# SentenceTransformer downloads each module directory named in modules.json
# whole, and from the repository root only what the torch backend reads:
# configs, tokenizer files and one weight format (safetensors when present).
# Root files for other runtimes, and directories no module names, are never
# fetched, so only they are left out of the count.
_OTHER_RUNTIME_SUFFIXES = (".onnx", ".h5", ".msgpack", ".ot", ".tflite", ".mlmodel")
MAX_MODULES_JSON_BYTES = 1024 * 1024


def module_dirs(modules_json: str) -> frozenset[str]:
    """The module directories a repository's modules.json names (root excluded)."""
    try:
        entries = json.loads(modules_json)
    except ValueError as e:
        raise RequestParamsError("Cannot determine Hub model size") from e
    if not isinstance(entries, list):
        raise RequestParamsError("Cannot determine Hub model size")
    dirs = set()
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str):
            raise RequestParamsError("Cannot determine Hub model size")
        path = path.strip("/")
        if path:
            dirs.add(path)
    return frozenset(dirs)


def loaded_file_sizes(files, modules: frozenset[str] = frozenset()) -> list[int | None]:
    """Sizes of the repository files a torch-backend load can download.

    ``files`` is an iterable of ``(path, size)``; ``modules`` the module
    directories from modules.json. Every file inside a module directory counts.
    """
    files = list(files)
    names = {name for name, _ in files}
    sizes = []
    for name, size in files:
        folder, _, base = name.rpartition("/")
        if folder:
            if any(folder == d or folder.startswith(f"{d}/") for d in modules):
                sizes.append(size)
            continue
        if base.endswith(_OTHER_RUNTIME_SUFFIXES):
            continue
        if base == "pytorch_model.bin" and "model.safetensors" in names:
            continue
        if (
            base.startswith("pytorch_model-")
            and base.endswith(".bin")
            and "model.safetensors.index.json" in names
        ):
            continue
        sizes.append(size)
    return sizes


def validation_error_detail(exc: Any) -> str:
    """The text a 422 answer carries: the refusal reason this service raised
    itself, or a generic message for anything else."""
    detail = getattr(exc, "detail", None)
    if getattr(exc, "status_code", None) == 422 and isinstance(detail, str):
        return detail
    return "Validation error"


def check_model_size(
    sizes: list[int | None] | None, limit: int = MAX_MODEL_BYTES
) -> None:
    if not sizes:
        raise RequestParamsError("Cannot determine Hub model size")
    total = 0
    for size in sizes:
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise RequestParamsError("Cannot determine Hub model size")
        total += size
    if total > limit:
        raise RequestParamsError(
            f"Hub model size {total} exceeds the {limit}-byte limit"
        )


def is_hub_model_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and _HUB_MODEL_ID.fullmatch(value) is not None
        and ".." not in value
    )


def is_builtin_module_ref(class_ref: Any) -> bool:
    """A model's modules.json may only name sentence-transformers' own modules."""
    return isinstance(class_ref, str) and class_ref.startswith("sentence_transformers.")


def instance_key(model_name: str, params: Mapping[str, Any]) -> str:
    """Cache key for a model instance. Arguments are hashed, so credentials
    never appear in the key (it is logged and returned in errors)."""
    if not params:
        return model_name
    picked = {name: params.get(name) for name in _INSTANCE_PARAMS.get(model_name, ())}
    digest = hashlib.sha256(
        json.dumps(picked, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    return f"{model_name}#{digest}"


def is_request_instance(key: str) -> bool:
    return "#" in key


def keys_to_unload(
    last_used: Mapping[str, float], cap: int = MAX_REQUEST_INSTANCES
) -> list[str]:
    """The least recently used request instances to unload so that one more
    fits under the cap. Fixed models never count and are never unloaded."""
    loaded = sorted(
        (used, key) for key, used in last_used.items() if is_request_instance(key)
    )
    return [key for _, key in loaded[: max(0, len(loaded) - cap + 1)]]
