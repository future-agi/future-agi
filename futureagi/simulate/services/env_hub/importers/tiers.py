"""Platform-side SPDX normalization and storage-tier classification for upstream pins."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType

from django.conf import settings as django_settings

from simulate.services.env_hub.importers.contracts import (
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
)
from simulate.services.env_hub.licenses import (
    LICENSE_TABLE,
    KnownLicenseSpdx,
    LicenseDecision,
    LicenseHosting,
    evaluate_licenses,
)

_WS_RE = re.compile(r"\s+")
_TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def upstream_import_enabled() -> bool:
    """Return True when ``ENV_HUB_UPSTREAM_IMPORT`` is enabled."""
    if django_settings.configured and hasattr(django_settings, "ENV_HUB_UPSTREAM_IMPORT"):
        return bool(getattr(django_settings, "ENV_HUB_UPSTREAM_IMPORT"))
    raw_env = os.environ.get("ENV_HUB_UPSTREAM_IMPORT")
    if raw_env is not None and raw_env.strip():
        return raw_env.strip().lower() in _TRUTHY_STRINGS
    return False

_UNKNOWN_TOKENS: frozenset[str] = frozenset(
    {"", "unknown", "unverified", "noassertion", "none", "null", "n/a"}
)

_SPDX_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        # Exact lowercase canonical forms
        **{spdx.value.lower(): spdx.value for spdx in KnownLicenseSpdx},
        # Common Hugging Face card / GitHub license aliases
        "apache2": KnownLicenseSpdx.APACHE_2_0.value,
        "apache-2": KnownLicenseSpdx.APACHE_2_0.value,
        "apache2.0": KnownLicenseSpdx.APACHE_2_0.value,
        "apache 2.0": KnownLicenseSpdx.APACHE_2_0.value,
        "apache license 2.0": KnownLicenseSpdx.APACHE_2_0.value,
        "apache software license": KnownLicenseSpdx.APACHE_2_0.value,
        "mit license": KnownLicenseSpdx.MIT.value,
        "bsd-2": KnownLicenseSpdx.BSD_2_CLAUSE.value,
        "bsd 2-clause": KnownLicenseSpdx.BSD_2_CLAUSE.value,
        "bsd-3": KnownLicenseSpdx.BSD_3_CLAUSE.value,
        "bsd 3-clause": KnownLicenseSpdx.BSD_3_CLAUSE.value,
        "bsd": KnownLicenseSpdx.BSD_3_CLAUSE.value,
        "isc license": KnownLicenseSpdx.ISC.value,
        "cc0": KnownLicenseSpdx.CC0_1_0.value,
        "cc0 1.0": KnownLicenseSpdx.CC0_1_0.value,
        "cc-by-4": KnownLicenseSpdx.CC_BY_4_0.value,
        "cc by 4.0": KnownLicenseSpdx.CC_BY_4_0.value,
        "cc-by": KnownLicenseSpdx.CC_BY_4_0.value,
        "cdla-permissive-2": KnownLicenseSpdx.CDLA_PERMISSIVE_2_0.value,
        "odc-by": KnownLicenseSpdx.ODC_BY_1_0.value,
        "cc-by-sa-4": KnownLicenseSpdx.CC_BY_SA_4_0.value,
        "cc by-sa 4.0": KnownLicenseSpdx.CC_BY_SA_4_0.value,
        "cc-by-sa": KnownLicenseSpdx.CC_BY_SA_4_0.value,
        "odbl": KnownLicenseSpdx.ODBL_1_0.value,
        "proprietary": KnownLicenseSpdx.PROPRIETARY.value,
        "cc-by-nc-4": KnownLicenseSpdx.CC_BY_NC_4_0.value,
        "cc by-nc 4.0": KnownLicenseSpdx.CC_BY_NC_4_0.value,
        "cc-by-nc": KnownLicenseSpdx.CC_BY_NC_4_0.value,
        "cc-by-nc-sa-4": KnownLicenseSpdx.CC_BY_NC_SA_4_0.value,
        "cc by-nc-sa 4.0": KnownLicenseSpdx.CC_BY_NC_SA_4_0.value,
        "cc-by-nc-sa": KnownLicenseSpdx.CC_BY_NC_SA_4_0.value,
        "cc-by-nd-4": KnownLicenseSpdx.CC_BY_ND_4_0.value,
        "cc by-nd 4.0": KnownLicenseSpdx.CC_BY_ND_4_0.value,
        "cc-by-nd": KnownLicenseSpdx.CC_BY_ND_4_0.value,
    }
)


def normalize_spdx(raw: str | None) -> str:
    """Normalize a raw HF/GitHub licence string into a canonical SPDX identifier.

    Unknown, missing, or unrecognized licences fail closed: unknown tokens return
    an empty string, and unrecognized strings are returned trimmed so
    `evaluate_licenses()` classifies them as `LicenseHosting.REFUSED`.
    """
    if not isinstance(raw, str):
        return ""
    cleaned = _WS_RE.sub(" ", raw.strip())
    if cleaned.lower().startswith("license:"):
        cleaned = cleaned[len("license:") :].strip()
    lowered = cleaned.lower()
    if lowered in _UNKNOWN_TOKENS:
        return ""
    if cleaned in LICENSE_TABLE:
        return cleaned
    return _SPDX_ALIASES.get(lowered, cleaned)


def _normalize_data_spdx(
    data_spdx: Iterable[str | Mapping[str, object]],
) -> tuple[str, ...]:
    if isinstance(data_spdx, (str, bytes)):
        raise TypeError(
            "data_spdx must be an iterable of SPDX strings or mappings, not a single string"
        )
    normalized: list[str] = []
    for item in data_spdx:
        if isinstance(item, str):
            normalized.append(normalize_spdx(item))
        elif isinstance(item, Mapping):
            raw_spdx = item.get("spdx")
            normalized.append(normalize_spdx(raw_spdx) if isinstance(raw_spdx, str) else "")
        else:
            normalized.append("")
    return tuple(normalized)


def classify_tier(
    package_spdx: str | None,
    data_spdx: Iterable[str | Mapping[str, object]] = (),
    *,
    featured: bool = False,
    gated: bool = False,
    private: bool = False,
) -> tuple[StorageTier, LicenseDecision]:
    """Classify an upstream repository into StorageTier (1/2/3) via closed SPDX table.

    Rules (mirroring ALK):
    - `REFUSED` (unknown/unrecognized/ND) -> raises `UpstreamIndexError(LICENSE_REFUSED)`
    - `BYO_ONLY`, `PRIVATE`, `gated=True`, or `private=True` -> `StorageTier.BYO`
    - `HOSTED` + `featured=True` -> `StorageTier.FEATURED`
    - `HOSTED` + `featured=False` -> `StorageTier.LONG_TAIL`
    """
    normalized_pkg = normalize_spdx(package_spdx)
    normalized_data = _normalize_data_spdx(data_spdx)
    decision = evaluate_licenses(normalized_pkg, normalized_data)

    if decision.hosting is LicenseHosting.REFUSED:
        label = normalized_pkg or "<unknown>"
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            f"Upstream licence {label!r} is refused or unrecognized by the closed SPDX table.",
            status_code=422,
        )

    if gated or private or decision.hosting in (
        LicenseHosting.BYO_ONLY,
        LicenseHosting.PRIVATE,
    ):
        return StorageTier.BYO, decision

    if decision.hosting is LicenseHosting.HOSTED:
        tier = StorageTier.FEATURED if featured else StorageTier.LONG_TAIL
        return tier, decision

    raise UpstreamIndexError(
        UpstreamErrorCode.LICENSE_REFUSED,
        f"Unsupported licence hosting outcome {decision.hosting!r}.",
        status_code=422,
    )


__all__ = [
    "classify_tier",
    "normalize_spdx",
    "upstream_import_enabled",
]
