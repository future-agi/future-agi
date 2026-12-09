"""Platform service boundary for URL-to-Gym source validation, dispatch, and provenance sync."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def validate_website_source(
    data: Mapping[str, Any],
    *,
    secret_refs: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Validate a ``website`` job source (SSRF, attestation, secret refs, sandbox_tenant rules)."""
    raise NotImplementedError("validate_website_source implemented in Wave 4 W4-P1")


def dispatch_metadata(job: Any) -> dict[str, Any]:
    """Return URL-to-Gym dispatch metadata to merge into the harness job payload."""
    raise NotImplementedError("dispatch_metadata implemented in Wave 4 W4-P1")


def authoring_egress(job: Any) -> frozenset[str]:
    """Return cloud browser provider API/WSS domains needed during website capture."""
    raise NotImplementedError("authoring_egress implemented in Wave 4 W4-P1")


def sync_provenance(job: Any, reader: Any) -> dict[str, Any] | None:
    """Read ``url-gym-provenance.json`` from authoring outputs and upsert ``HarnessUrlGymBuild``."""
    raise NotImplementedError("sync_provenance implemented in Wave 4 W4-P1")


__all__ = [
    "authoring_egress",
    "dispatch_metadata",
    "sync_provenance",
    "validate_website_source",
]
