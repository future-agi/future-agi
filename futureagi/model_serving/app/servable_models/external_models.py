import math
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import openai
import structlog
from huggingface_hub import HfApi, constants, hf_hub_download
from huggingface_hub.utils import RepositoryNotFoundError, _http
from sentence_transformers import SentenceTransformer
from transformers.utils import hub as transformers_hub

from app.utils.request_params import (
    MAX_MODULES_JSON_BYTES,
    OUTSIDE_MODULE_PATH,
    RequestParamsError,
    check_model_config,
    check_model_size,
    check_sbert_config,
    files_to_fetch,
    is_builtin_module_ref,
    is_hub_model_id,
    is_model_config,
    is_sbert_config,
    module_dirs,
    resolves_inside,
)

from .base import ModelServing

logger = structlog.get_logger(__name__)


class OpenAIEmbeddingModel(ModelServing):
    """
    A wrapper for OpenAI's embedding models.
    """

    def __init__(self, model: str, api_key: str, **kwargs):
        super().__init__()  # type: ignore[safe-super]
        self.model_name = model
        self.api_key = api_key
        try:
            self.client = openai.OpenAI(api_key=self.api_key)
            logger.info(f"Initialized OpenAI client for model: {model}")
        except Exception as e:
            logger.error(f"Failed to initialize OpenAI client: {e}")
            raise

    def preprocess(self, data: list[str]) -> list[str]:
        """
        No preprocessing needed for OpenAI text.
        """
        return data

    def forward(self, data: list[str]) -> list[list[float]]:
        """
        Generate embeddings using the OpenAI API.
        """
        try:
            response = self.client.embeddings.create(model=self.model_name, input=data)
            embeddings = [item.embedding for item in response.data]
            return embeddings
        except Exception as e:
            logger.error(f"Error during OpenAI inference: {e}")
            raise

    def postprocess(self, output: Any) -> Any:
        """
        No postprocessing needed for the embeddings.
        """
        return output


class _BuiltInModulesOnly(SentenceTransformer):
    """Loads a model whose modules.json names only sentence-transformers'
    own module classes; any other class reference is refused."""

    _model_serving_staging_dir: tempfile.TemporaryDirectory[str] | None

    def _load_module_class_from_ref(self, class_ref, *args, **kwargs):
        if not is_builtin_module_ref(class_ref):
            raise RequestParamsError(
                f"Model module type '{class_ref}' is not a sentence-transformers module"
            )
        return super()._load_module_class_from_ref(class_ref, *args, **kwargs)


def _hub_offline() -> bool:
    # Offline installs load only what is already in the local cache, so no
    # download can happen and there is no Hub to ask about sizes. Either
    # variable turns the Hub client offline.
    return any(
        os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}
        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    )


def _cache_dir() -> str | None:
    # The folder SentenceTransformer itself caches Hub downloads in, so files
    # fetched here share the deployment's model cache.
    return os.getenv("SENTENCE_TRANSFORMERS_HOME") or None


def _checked_hub_files(model: str) -> tuple[str, str, list[str], frozenset[str]]:
    """Look the model up on the Hub, apply the size limit to the files a load
    downloads, and return the repo id, the commit SHA, those file names and
    the module directories modules.json names."""
    api = HfApi()
    try:
        try:
            info = api.model_info(model, files_metadata=True)
        except RepositoryNotFoundError:
            if "/" in model:
                raise
            # SentenceTransformer also accepts short names from its own namespace.
            info = api.model_info(f"sentence-transformers/{model}", files_metadata=True)
    except Exception as e:
        raise RequestParamsError("Cannot determine Hub model size") from e

    # A bare id can be rewritten by SentenceTransformer to a different repo.
    if not info.sha or not info.id or "/" not in info.id:
        raise RequestParamsError("Cannot determine Hub model revision")
    if not info.siblings:
        raise RequestParamsError("Cannot determine Hub model size")
    files = [(getattr(file, "rfilename", ""), file.size) for file in info.siblings]
    modules = _module_dirs(info.id, info.sha, files)
    picked = files_to_fetch(files, modules)
    check_model_size([size for _, size in picked])
    return info.id, info.sha, [name for name, _ in picked], modules


def _module_dirs(repo_id: str, revision: str, files: list) -> frozenset[str]:
    sizes = {name: size for name, size in files if isinstance(name, str)}
    if "modules.json" not in sizes:
        return frozenset()
    size = sizes["modules.json"]
    if not isinstance(size, int) or size > MAX_MODULES_JSON_BYTES:
        raise RequestParamsError("Cannot determine Hub model size")
    try:
        path = hf_hub_download(
            repo_id, "modules.json", revision=revision, cache_dir=_cache_dir()
        )
        return module_dirs(Path(path).read_text())
    except RequestParamsError:
        raise
    except Exception as e:
        raise RequestParamsError("Cannot determine Hub model size") from e


def _safe_hub_path(name: str) -> PurePosixPath:
    """Return a safe relative path for a Hub filename."""
    parts = name.split("/")
    if (
        not name
        or "\\" in name
        or "\x00" in name
        or PurePosixPath(name).is_absolute()
        or PureWindowsPath(name).drive
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise RequestParamsError("Cannot determine Hub model size")
    return PurePosixPath(name)


# Every per-load directory is named with this prefix, directly inside the
# model's folder in the Hub cache (the parent of its snapshots/ folder).
_STAGING_PREFIX = ".model-serving-load-"
_DEFAULT_STAGING_MAX_AGE_HOURS = 24.0
_swept_staging_roots: set[str] = set()
_sweep_lock = threading.Lock()


def _staging_max_age_seconds() -> float:
    raw = os.getenv("MODEL_SERVING_STAGING_MAX_AGE_HOURS", "").strip()
    try:
        hours = float(raw) if raw else _DEFAULT_STAGING_MAX_AGE_HOURS
    except ValueError:
        hours = _DEFAULT_STAGING_MAX_AGE_HOURS
    if not math.isfinite(hours) or hours < 0:
        hours = _DEFAULT_STAGING_MAX_AGE_HOURS
    return hours * 3600


def _sweep_stale_staging(staging_root: Path) -> None:
    """Remove per-load directories left in ``staging_root`` by a process that
    stopped before cleaning up, once per folder per process.

    Only real directories (never symlinks) directly inside ``staging_root``
    whose name has the staging prefix and that are older than
    MODEL_SERVING_STAGING_MAX_AGE_HOURS are removed. A failure is logged and
    never fails the load.
    """
    key = os.path.realpath(staging_root)
    with _sweep_lock:
        if key in _swept_staging_roots:
            return
        _swept_staging_roots.add(key)
    cutoff = time.time() - _staging_max_age_seconds()
    try:
        with os.scandir(staging_root) as entries:
            stale = [
                entry.path
                for entry in entries
                if entry.name.startswith(_STAGING_PREFIX)
                and entry.is_dir(follow_symlinks=False)
                and entry.stat(follow_symlinks=False).st_mtime < cutoff
            ]
    except OSError as e:
        logger.warning("model_staging_sweep_list_failed", error=str(e))
        return
    for path in stale:
        try:
            shutil.rmtree(path)
        except OSError as e:
            logger.warning("model_staging_sweep_remove_failed", path=path, error=str(e))


def _stage_file(source: Path, destination: Path) -> None:
    """Link ``source`` at ``destination``, or copy it where hardlinks are not
    supported. Neither ever replaces an existing entry."""
    try:
        os.link(source, destination)
        return
    except FileExistsError as e:
        raise RequestParamsError("Hub model file names collide") from e
    except OSError:
        # Some cache filesystems do not support hardlinks; copy only in that
        # case. The Hub cache itself is never modified or deleted.
        pass
    try:
        with open(source, "rb") as src, open(destination, "xb") as dst:
            shutil.copyfileobj(src, dst)
    except FileExistsError as e:
        raise RequestParamsError("Hub model file names collide") from e


def _read_config(path: Path) -> str:
    with open(path, "rb") as config:
        data = config.read(MAX_MODULES_JSON_BYTES + 1)
    if len(data) > MAX_MODULES_JSON_BYTES:
        raise RequestParamsError("Cannot determine Hub model config")
    try:
        return data.decode()
    except UnicodeDecodeError as e:
        raise RequestParamsError("Cannot determine Hub model config") from e


def _fetch_files(
    repo_id: str, revision: str, names: list[str], modules: frozenset[str]
) -> tempfile.TemporaryDirectory[str]:
    """Download named files at ``revision`` into an isolated per-load tree.

    Hardlinks avoid a second copy of large weights while keeping the staged
    tree limited to the exact names this invocation checked and fetched.
    """
    snapshot_dirs = set()
    downloaded_files = []
    for name in names:
        relative = _safe_hub_path(name)
        downloaded = Path(
            hf_hub_download(repo_id, name, revision=revision, cache_dir=_cache_dir())
        )
        snapshot = downloaded
        for _ in relative.parts:
            snapshot = snapshot.parent
        snapshot_dirs.add(snapshot)
        downloaded_files.append((name, relative, downloaded))
    if len(snapshot_dirs) != 1:
        raise RequestParamsError("Cannot determine Hub model revision")
    snapshot = snapshot_dirs.pop()

    # Keep the temporary tree on the Hub cache filesystem when possible so
    # regular hardlinks work even when the system temp directory is elsewhere.
    staging_root = snapshot.parent.parent
    _sweep_stale_staging(staging_root)
    staged = tempfile.TemporaryDirectory(
        prefix=_STAGING_PREFIX, dir=staging_root, ignore_cleanup_errors=True
    )
    root = Path(staged.name)
    try:
        for _, relative, downloaded in downloaded_files:
            destination = root.joinpath(*relative.parts)
            # Nothing may be written through a symlink out of the staged tree.
            if not resolves_inside(root, relative.parent.as_posix()):
                raise RequestParamsError(OUTSIDE_MODULE_PATH)
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = downloaded.resolve(strict=True)
            if not source.is_file():
                raise RequestParamsError("Cannot determine Hub model revision")
            _stage_file(source, destination)

        for module in modules:
            if not resolves_inside(root, module):
                raise RequestParamsError(OUTSIDE_MODULE_PATH)
        for name in names:
            config = root.joinpath(*_safe_hub_path(name).parts)
            if is_sbert_config(name):
                check_sbert_config(_read_config(config), root)
            if is_model_config(name):
                check_model_config(_read_config(config))
        return staged
    except BaseException:
        staged.cleanup()
        raise


# Hub and Transformers consult process-wide state, not thread-local state.
# Hold this from the first counted lookup until the constructor has returned.
_hub_load_lock = threading.Lock()


def _construct_offline(path: str, **kwargs) -> _BuiltInModulesOnly:
    hub_offline = constants.HF_HUB_OFFLINE
    has_legacy_tf_flag = hasattr(transformers_hub, "_is_offline_mode")
    transformers_offline = (
        transformers_hub._is_offline_mode if has_legacy_tf_flag else None
    )
    has_legacy_backend = hasattr(_http, "configure_http_backend") and hasattr(
        _http, "_GLOBAL_BACKEND_FACTORY"
    )
    backend = (
        getattr(_http, "_GLOBAL_BACKEND_FACTORY", None) if has_legacy_backend else None
    )
    set_client_factory = getattr(_http, "set_client_factory", None)
    has_client_factory = callable(set_client_factory) and hasattr(
        _http, "_GLOBAL_CLIENT_FACTORY"
    )
    client_factory = (
        getattr(_http, "_GLOBAL_CLIENT_FACTORY", None) if has_client_factory else None
    )
    try:
        constants.HF_HUB_OFFLINE = True
        if has_legacy_tf_flag:
            transformers_hub._is_offline_mode = True
        if has_legacy_backend:
            _http.configure_http_backend()
        elif has_client_factory:
            # Drop any cached live client and refuse Hub session creation while offline.
            def _offline_client_factory():
                raise _http.OfflineModeIsEnabled(
                    "Cannot create HTTP session while loading staged model offline."
                )

            assert callable(set_client_factory)
            set_client_factory(_offline_client_factory)
        return _BuiltInModulesOnly(path, trust_remote_code=False, **kwargs)
    finally:
        constants.HF_HUB_OFFLINE = hub_offline
        if has_legacy_tf_flag:
            transformers_hub._is_offline_mode = transformers_offline
        if has_legacy_backend:
            if backend is not None:
                _http.configure_http_backend(backend)
            else:
                _http.configure_http_backend()
        elif has_client_factory:
            assert callable(set_client_factory)
            set_client_factory(client_factory)


def _load_checked(model: str) -> SentenceTransformer:
    with _hub_load_lock:
        if _hub_offline():
            return _construct_offline(model, revision=None)
        repo_id, revision, names, modules = _checked_hub_files(model)
        staged = _fetch_files(repo_id, revision, names, modules)
        try:
            loaded = _construct_offline(staged.name, local_files_only=True)
            # The model owns its staged files until garbage collection.
            loaded._model_serving_staging_dir = staged
            return loaded
        except BaseException:
            staged.cleanup()
            raise


class HuggingFaceEmbeddingModel(ModelServing):
    """
    A wrapper for Hugging Face's sentence-transformer models.
    """

    def __init__(self, model: str, **kwargs):
        super().__init__()  # type: ignore[safe-super]
        if not is_hub_model_id(model):
            raise RequestParamsError("'model' must be a Hugging Face model id")
        self.model_name = model
        try:
            # A model named in a request loads without code from its repository.
            self.model = _load_checked(self.model_name)
            logger.info(f"Loaded HuggingFace model: {self.model_name}")
        except Exception as e:
            logger.error(f"Failed to load HuggingFace model {self.model_name}: {e}")
            raise

    def preprocess(self, data: list[str]) -> list[str]:
        """
        No preprocessing needed for sentence-transformer text.
        """
        return data

    def forward(self, data: list[str]) -> list[list[float]]:
        """
        Generate embeddings using a local SentenceTransformer model.
        """
        try:
            embeddings = self.model.encode(data, convert_to_tensor=False)
            return embeddings
        except Exception as e:
            logger.error(f"Error during HuggingFace inference: {e}")
            raise

    def postprocess(self, output: Any) -> Any:
        """
        No postprocessing needed for the embeddings.
        """
        return output
