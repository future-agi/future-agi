"""Closed SPDX licence table and hosting policy for Environment Hub versions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from simulate.models.env_hub import EnvHubVisibility, UnknownLicenseSpdx


class LicenseHosting(StrEnum):
    HOSTED = "hosted"
    PRIVATE = "private"
    BYO_ONLY = "byo_only"
    REFUSED = "refused"


class LicenseClass(StrEnum):
    OPEN = "open"
    SHARE_ALIKE = "share_alike"
    PROPRIETARY = "proprietary"
    NON_COMMERCIAL = "non_commercial"
    NO_DERIVATIVES = "no_derivatives"
    UNKNOWN = "unknown"


class LicenseErrorCode(StrEnum):
    LICENSE_BYO_ONLY = "license_byo_only"
    LICENSE_UNVERIFIED = "license_unverified"
    LICENSE_PRIVATE_ONLY = "license_private_only"


class KnownLicenseSpdx(StrEnum):
    APACHE_2_0 = "Apache-2.0"
    MIT = "MIT"
    BSD_2_CLAUSE = "BSD-2-Clause"
    BSD_3_CLAUSE = "BSD-3-Clause"
    ISC = "ISC"
    CC0_1_0 = "CC0-1.0"
    CC_BY_4_0 = "CC-BY-4.0"
    CDLA_PERMISSIVE_2_0 = "CDLA-Permissive-2.0"
    ODC_BY_1_0 = "ODC-By-1.0"
    CC_BY_SA_4_0 = "CC-BY-SA-4.0"
    ODBL_1_0 = "ODbL-1.0"
    PROPRIETARY = "LicenseRef-Proprietary"
    CC_BY_NC_4_0 = "CC-BY-NC-4.0"
    CC_BY_NC_SA_4_0 = "CC-BY-NC-SA-4.0"
    CC_BY_ND_4_0 = "CC-BY-ND-4.0"


@dataclass(frozen=True, slots=True)
class LicenseRule:
    license_class: LicenseClass
    hosting: LicenseHosting
    notice_required: bool
    forks_keep_licence: bool


@dataclass(frozen=True, slots=True)
class LicenseDecision:
    hosting: LicenseHosting
    notice_required: bool
    forks_keep_licence: bool
    commercial_safe: bool
    byo_only: bool
    allowed_public: bool
    allowed_private: bool
    error_code: LicenseErrorCode | None

    def allows_visibility(self, visibility: EnvHubVisibility) -> bool:
        if visibility == EnvHubVisibility.PUBLIC:
            return self.allowed_public
        if visibility == EnvHubVisibility.PRIVATE:
            return self.allowed_private
        return False

    def error_for_visibility(
        self, visibility: EnvHubVisibility
    ) -> LicenseErrorCode | None:
        if self.allows_visibility(visibility):
            return None
        if self.error_code is not None:
            return self.error_code
        if (
            visibility == EnvHubVisibility.PUBLIC
            and self.hosting is LicenseHosting.PRIVATE
        ):
            return LicenseErrorCode.LICENSE_PRIVATE_ONLY
        return LicenseErrorCode.LICENSE_UNVERIFIED


_HOSTING_STRICTNESS: Mapping[LicenseHosting, int] = MappingProxyType(
    {
        LicenseHosting.HOSTED: 0,
        LicenseHosting.PRIVATE: 1,
        LicenseHosting.BYO_ONLY: 2,
        LicenseHosting.REFUSED: 3,
    }
)

_CLASS_RULES: Mapping[LicenseClass, LicenseRule] = MappingProxyType(
    {
        LicenseClass.OPEN: LicenseRule(
            license_class=LicenseClass.OPEN,
            hosting=LicenseHosting.HOSTED,
            notice_required=True,
            forks_keep_licence=False,
        ),
        LicenseClass.SHARE_ALIKE: LicenseRule(
            license_class=LicenseClass.SHARE_ALIKE,
            hosting=LicenseHosting.HOSTED,
            notice_required=True,
            forks_keep_licence=True,
        ),
        LicenseClass.PROPRIETARY: LicenseRule(
            license_class=LicenseClass.PROPRIETARY,
            hosting=LicenseHosting.PRIVATE,
            notice_required=False,
            forks_keep_licence=False,
        ),
        LicenseClass.NON_COMMERCIAL: LicenseRule(
            license_class=LicenseClass.NON_COMMERCIAL,
            hosting=LicenseHosting.BYO_ONLY,
            notice_required=True,
            forks_keep_licence=False,
        ),
        LicenseClass.NO_DERIVATIVES: LicenseRule(
            license_class=LicenseClass.NO_DERIVATIVES,
            hosting=LicenseHosting.REFUSED,
            notice_required=False,
            forks_keep_licence=False,
        ),
        LicenseClass.UNKNOWN: LicenseRule(
            license_class=LicenseClass.UNKNOWN,
            hosting=LicenseHosting.REFUSED,
            notice_required=False,
            forks_keep_licence=False,
        ),
    }
)

_UNKNOWN_RULE = _CLASS_RULES[LicenseClass.UNKNOWN]

LICENSE_TABLE: Mapping[str, LicenseRule] = MappingProxyType(
    {
        KnownLicenseSpdx.APACHE_2_0.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.MIT.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.BSD_2_CLAUSE.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.BSD_3_CLAUSE.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.ISC.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.CC0_1_0.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.CC_BY_4_0.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.CDLA_PERMISSIVE_2_0.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.ODC_BY_1_0.value: _CLASS_RULES[LicenseClass.OPEN],
        KnownLicenseSpdx.CC_BY_SA_4_0.value: _CLASS_RULES[LicenseClass.SHARE_ALIKE],
        KnownLicenseSpdx.ODBL_1_0.value: _CLASS_RULES[LicenseClass.SHARE_ALIKE],
        KnownLicenseSpdx.PROPRIETARY.value: _CLASS_RULES[LicenseClass.PROPRIETARY],
        KnownLicenseSpdx.CC_BY_NC_4_0.value: _CLASS_RULES[LicenseClass.NON_COMMERCIAL],
        KnownLicenseSpdx.CC_BY_NC_SA_4_0.value: _CLASS_RULES[LicenseClass.NON_COMMERCIAL],
        KnownLicenseSpdx.CC_BY_ND_4_0.value: _CLASS_RULES[LicenseClass.NO_DERIVATIVES],
    }
)

_DATA_SPDX_KEY = "spdx"


def classify_license(spdx: str) -> LicenseRule:
    """Return the closed-table rule for an exact SPDX identifier, failing closed."""
    if not isinstance(spdx, str):
        return _UNKNOWN_RULE
    return LICENSE_TABLE.get(spdx, _UNKNOWN_RULE)


def extract_data_license_spdx(
    data_licenses: Iterable[str | Mapping[str, object]],
) -> tuple[str, ...]:
    """Normalize string or dict data-licence entries into SPDX identifiers."""
    if isinstance(data_licenses, (str, bytes)):
        raise TypeError(
            "data_licenses must be an iterable of SPDX identifiers or mappings, not a single string"
        )
    extracted: list[str] = []
    for entry in data_licenses:
        if isinstance(entry, str):
            extracted.append(entry)
        elif isinstance(entry, Mapping):
            spdx_value = entry.get(_DATA_SPDX_KEY)
            extracted.append(
                spdx_value
                if isinstance(spdx_value, str)
                else UnknownLicenseSpdx.EMPTY.value
            )
        else:
            extracted.append(UnknownLicenseSpdx.EMPTY.value)
    return tuple(extracted)


def evaluate_licenses(
    package_spdx: str,
    data_licenses: Iterable[str | Mapping[str, object]] = (),
) -> LicenseDecision:
    """Compute hosting and policy flags from the strictest of package and data licences."""
    data_spdx = extract_data_license_spdx(data_licenses)
    rules = (
        classify_license(package_spdx),
        *(classify_license(spdx) for spdx in data_spdx),
    )
    hosting = max(
        (rule.hosting for rule in rules),
        key=_HOSTING_STRICTNESS.__getitem__,
    )

    if hosting is LicenseHosting.REFUSED:
        return LicenseDecision(
            hosting=LicenseHosting.REFUSED,
            notice_required=False,
            forks_keep_licence=False,
            commercial_safe=False,
            byo_only=False,
            allowed_public=False,
            allowed_private=False,
            error_code=LicenseErrorCode.LICENSE_UNVERIFIED,
        )

    notice_required = any(rule.notice_required for rule in rules)
    forks_keep_licence = any(rule.forks_keep_licence for rule in rules)
    commercial_safe = hosting is LicenseHosting.HOSTED
    byo_only = hosting is LicenseHosting.BYO_ONLY
    allowed_public = hosting is LicenseHosting.HOSTED
    allowed_private = hosting in (LicenseHosting.HOSTED, LicenseHosting.PRIVATE)
    error_code = LicenseErrorCode.LICENSE_BYO_ONLY if byo_only else None

    return LicenseDecision(
        hosting=hosting,
        notice_required=notice_required,
        forks_keep_licence=forks_keep_licence,
        commercial_safe=commercial_safe,
        byo_only=byo_only,
        allowed_public=allowed_public,
        allowed_private=allowed_private,
        error_code=error_code,
    )


__all__ = [
    "LICENSE_TABLE",
    "KnownLicenseSpdx",
    "LicenseClass",
    "LicenseDecision",
    "LicenseErrorCode",
    "LicenseHosting",
    "LicenseRule",
    "classify_license",
    "evaluate_licenses",
    "extract_data_license_spdx",
]
