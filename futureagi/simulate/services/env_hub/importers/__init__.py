"""Platform Env Hub external importers package and materializer registry."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from .contracts import (
    OCI_DIGEST_RE,
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    REPO_RE,
    SHA40_RE,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    HeadResult,
    HeadStatus,
    MaterializerPort,
    SourceKind,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
    UpstreamSource,
)

if TYPE_CHECKING:
    from simulate.models.env_hub_upstream import EnvHubUpstreamPin

__all__ = [
    "OCI_DIGEST_RE",
    "PIN_SCHEMA_ID",
    "PIN_SCHEMA_PATH",
    "REPO_RE",
    "SHA40_RE",
    "UPSTREAM_LOCK_FILENAME",
    "Ecosystem",
    "HeadResult",
    "HeadStatus",
    "MaterializerPort",
    "NoOpMaterializer",
    "SourceKind",
    "StorageTier",
    "UpstreamErrorCode",
    "UpstreamIndexError",
    "UpstreamProbe",
    "UpstreamRef",
    "UpstreamSource",
    "get_materializer",
    "register_materializer",
]


class NoOpMaterializer:
    """Default no-op port used before W7 materializer is registered."""

    def request(self, pin: EnvHubUpstreamPin) -> str:
        return f"noop:{pin.id}"


_MATERIALIZER: MaterializerPort | None = None


def register_materializer(port: MaterializerPort | None) -> None:
    """Register (or clear, with None) the active MaterializerPort."""
    global _MATERIALIZER
    _MATERIALIZER = port


def get_materializer() -> MaterializerPort:
    """Return the registered MaterializerPort, lazily loading materialize.py if present."""
    global _MATERIALIZER
    if _MATERIALIZER is not None:
        return _MATERIALIZER
    try:
        mod = importlib.import_module(f"{__name__}.materialize")
        factory = getattr(mod, "get_default_materializer", None)
        if callable(factory):
            _MATERIALIZER = factory()
            return _MATERIALIZER
    except ModuleNotFoundError as exc:
        if exc.name != f"{__name__}.materialize":
            raise
    return NoOpMaterializer()
