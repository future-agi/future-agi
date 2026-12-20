"""In-code registry of Future AGI API clients and their lifecycle states.

Lifecycle states are computed from calendar dates on every read — no cron job,
no database state, and self-hosted deployments receive the same registry with
each release.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

from packaging.version import InvalidVersion, Version

ClientLanguage = Literal["python", "typescript", "go"]
ClientLifecycle = Literal["platform", "maintained"]
ClientStatus = Literal["current", "maintained", "deprecated", "unsupported", "removed"]

UNIDENTIFIED_CLIENT_ID = "unidentified"
UNIDENTIFIED_CLIENT_NAME = "Unidentified client"

_UA_HEAD_LIMIT = 512
_UA_VERSION_MAX_LEN = 32
_UA_TOKEN_RE = re.compile(r"^([A-Za-z0-9._-]+)(?:/([^\s/]+))?$")
_VERSION_CHARS_RE = re.compile(r"^v?[0-9][0-9A-Za-z.+-]{0,31}$")


@dataclass(frozen=True)
class MigrationRow:
    """One old-to-new mapping row shown in the migration guide drawer."""

    label: str
    old: str
    new: str


@dataclass(frozen=True)
class ClientSpec:
    """Static definition of a single client surface (package + modules + UA)."""

    id: str
    name: str
    package: str
    language: ClientLanguage
    ua_product: str
    lifecycle: ClientLifecycle
    import_patterns: tuple[str, ...] = ()
    replacement_id: str | None = None
    deprecated_on: date | None = None
    unsupported_from: date | None = None
    removed_in: str | None = None
    guide_url: str | None = None
    migration: tuple[MigrationRow, ...] = ()
    rollback_pin: str | None = None
    import_notice: str | None = None


_REGISTRY: tuple[ClientSpec, ...] = (
    ClientSpec(
        id="python-sdk",
        name="Python SDK",
        package="futureagi",
        language="python",
        ua_product="futureagi-python",
        lifecycle="platform",
        import_patterns=(
            "fi.platform",
            "from fi import Client",
            "from fi import AsyncClient",
            "fi.Client",
            "fi.AsyncClient",
        ),
    ),
    ClientSpec(
        id="typescript-sdk",
        name="TypeScript SDK",
        package="@future-agi/sdk",
        language="typescript",
        ua_product="futureagi-typescript",
        lifecycle="platform",
        import_patterns=("@future-agi/sdk/platform",),
    ),
    ClientSpec(
        id="python-handwritten",
        name="Python SDK modules",
        package="futureagi",
        language="python",
        ua_product="futureagi-python-handwritten",
        lifecycle="platform",
        import_patterns=(
            "fi.datasets",
            "fi.prompt",
            "fi.kb",
            "fi.queues",
            "fi.annotations",
            "fi.api.apikeys",
        ),
    ),
    ClientSpec(
        id="typescript-handwritten",
        name="TypeScript SDK modules",
        package="@future-agi/sdk",
        language="typescript",
        ua_product="futureagi-typescript-handwritten",
        lifecycle="platform",
        import_patterns=("@future-agi/sdk",),
    ),
    ClientSpec(
        id="cli",
        name="Future AGI CLI",
        package="futureagi-cli",
        language="go",
        ua_product="fi",
        lifecycle="platform",
    ),
    ClientSpec(
        id="traceai",
        name="traceAI",
        package="fi-instrumentation-otel",
        language="python",
        ua_product="",
        lifecycle="maintained",
        import_patterns=("fi_instrumentation", "traceai_"),
    ),
    ClientSpec(
        id="alk",
        name="Agent learning kit",
        package="agent-learning-kit",
        language="python",
        ua_product="agent-learning-kit",
        lifecycle="maintained",
        import_patterns=("fi.alk",),
    ),
    ClientSpec(
        id="gateway-python",
        name="Gateway Python SDK",
        package="agentcc",
        language="python",
        ua_product="",
        lifecycle="platform",
        import_patterns=("agentcc",),
    ),
    ClientSpec(
        id="gateway-typescript",
        name="Gateway TypeScript SDK",
        package="@agentcc/client",
        language="typescript",
        ua_product="",
        lifecycle="platform",
        import_patterns=("@agentcc/client",),
    ),
)


def validate_registry(entries: tuple[ClientSpec, ...]) -> None:
    """Enforce registry invariants so invalid deprecation entries fail fast."""
    seen_ids: set[str] = set()
    seen_ua_products: set[str] = set()

    for spec in entries:
        if not spec.id or spec.id == UNIDENTIFIED_CLIENT_ID:
            raise ValueError(f"Invalid client registry id: {spec.id!r}")
        if spec.id in seen_ids:
            raise ValueError(f"Duplicate client registry id: {spec.id!r}")
        seen_ids.add(spec.id)

        if spec.ua_product:
            if spec.ua_product in seen_ua_products:
                raise ValueError(
                    f"Duplicate client registry ua_product: {spec.ua_product!r}"
                )
            seen_ua_products.add(spec.ua_product)

        if spec.lifecycle == "maintained":
            forbidden = [
                field
                for field, value in (
                    ("deprecated_on", spec.deprecated_on),
                    ("unsupported_from", spec.unsupported_from),
                    ("removed_in", spec.removed_in),
                    ("replacement_id", spec.replacement_id),
                    ("guide_url", spec.guide_url),
                    ("migration", spec.migration),
                    ("rollback_pin", spec.rollback_pin),
                    ("import_notice", spec.import_notice),
                )
                if value
            ]
            if forbidden:
                raise ValueError(
                    f"Maintained client {spec.id!r} cannot set deprecation fields: "
                    f"{', '.join(forbidden)}"
                )
            continue

        if spec.removed_in is not None and spec.unsupported_from is None:
            raise ValueError(
                f"Client {spec.id!r}: removed_in requires unsupported_from"
            )

        if spec.unsupported_from is not None and spec.deprecated_on is None:
            raise ValueError(
                f"Client {spec.id!r}: unsupported_from requires deprecated_on"
            )

        if spec.deprecated_on is not None:
            if spec.unsupported_from is None:
                raise ValueError(
                    f"Client {spec.id!r}: deprecated_on requires unsupported_from"
                )
            if spec.unsupported_from <= spec.deprecated_on:
                raise ValueError(
                    f"Client {spec.id!r}: unsupported_from must be after deprecated_on"
                )
            if not spec.guide_url:
                raise ValueError(
                    f"Client {spec.id!r}: deprecated_on requires guide_url"
                )
            if not spec.replacement_id:
                raise ValueError(
                    f"Client {spec.id!r}: deprecated_on requires replacement_id"
                )
            if not spec.migration:
                raise ValueError(
                    f"Client {spec.id!r}: deprecated_on requires at least one MigrationRow"
                )

    for spec in entries:
        if spec.replacement_id is not None:
            if spec.replacement_id == spec.id:
                raise ValueError(
                    f"Client {spec.id!r}: replacement_id cannot reference itself"
                )
            if spec.replacement_id not in seen_ids:
                raise ValueError(
                    f"Client {spec.id!r}: unknown replacement_id {spec.replacement_id!r}"
                )


def registry() -> tuple[ClientSpec, ...]:
    """Return the immutable client registry."""
    return _REGISTRY


def registry_by_id(
    entries: tuple[ClientSpec, ...] | None = None,
) -> dict[str, ClientSpec]:
    specs = registry() if entries is None else entries
    return {spec.id: spec for spec in specs}


def status(spec: ClientSpec, today: date) -> ClientStatus:
    """Compute a client's current lifecycle status from registry dates."""
    if spec.lifecycle == "maintained":
        return "maintained"
    if spec.removed_in is not None:
        return "removed"
    if spec.unsupported_from is not None and today >= spec.unsupported_from:
        return "unsupported"
    if spec.deprecated_on is not None and today >= spec.deprecated_on:
        return "deprecated"
    return "current"


def format_notice_date(value: date) -> str:
    """Format a lifecycle date for user-facing notices (e.g. '15 Jun 2027')."""
    return f"{value.day} {value.strftime('%b %Y')}"


def format_import_notice(spec: ClientSpec) -> str:
    """Build the import warning text shown in the migration guide drawer."""
    if spec.import_notice:
        return spec.import_notice
    if spec.import_patterns:
        surface = f"{spec.package}: {', '.join(spec.import_patterns)} are deprecated"
    else:
        surface = f"{spec.package} is deprecated"
    parts = [surface]
    if spec.unsupported_from is not None:
        parts.append(f"fixes stop {format_notice_date(spec.unsupported_from)}")
    if spec.guide_url:
        parts.append(spec.guide_url)
    return " · ".join(parts)


def _parse_version(raw: str | None) -> str | None:
    if (
        not raw
        or len(raw) > _UA_VERSION_MAX_LEN
        or not _VERSION_CHARS_RE.fullmatch(raw)
    ):
        return None
    try:
        parsed = Version(raw)
    except InvalidVersion:
        return None
    # Store only the normalized PEP 440 public version (never a +local segment).
    public = parsed.public
    return public if len(public) <= _UA_VERSION_MAX_LEN else None


def _build_ua_product_map(entries: tuple[ClientSpec, ...]) -> dict[str, ClientSpec]:
    return {spec.ua_product: spec for spec in entries if spec.ua_product}


validate_registry(_REGISTRY)
_UA_PRODUCT_MAP: dict[str, ClientSpec] = _build_ua_product_map(_REGISTRY)


def match_user_agent(
    ua: str | None,
    entries: tuple[ClientSpec, ...] | None = None,
) -> tuple[str, str | None]:
    """Match an allowlisted product/version token at the start of a User-Agent.

    Never returns raw User-Agent text; unknown tokens map to ``("unidentified", None)``
    and invalid or oversized versions map to ``None``.
    """
    if not isinstance(ua, str) or not ua:
        return (UNIDENTIFIED_CLIENT_ID, None)
    head = ua[:_UA_HEAD_LIMIT].lstrip()
    if not head:
        return (UNIDENTIFIED_CLIENT_ID, None)
    first_token = head.split(None, 1)[0]
    match = _UA_TOKEN_RE.fullmatch(first_token)
    if not match:
        return (UNIDENTIFIED_CLIENT_ID, None)

    specs = registry() if entries is None else entries
    by_product = _UA_PRODUCT_MAP if specs is _REGISTRY else _build_ua_product_map(specs)
    spec = by_product.get(match.group(1))
    if spec is None:
        return (UNIDENTIFIED_CLIENT_ID, None)

    return (spec.id, _parse_version(match.group(2)))
