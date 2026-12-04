"""Read-only selectors for per-workspace API client usage and lifecycle notices."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TypedDict

from django.utils import timezone

from accounts import client_registry
from accounts.client_registry import (
    UNIDENTIFIED_CLIENT_ID,
    UNIDENTIFIED_CLIENT_NAME,
    ClientLanguage,
    ClientSpec,
    ClientStatus,
    format_import_notice,
    status,
)
from accounts.models.client_usage import ClientUsage
from accounts.models.workspace import Workspace

WINDOW_DAYS = 30

_NOTICE_STATUSES = frozenset({"deprecated", "unsupported", "removed"})
_STATUS_SORT_RANK: dict[str, int] = {
    "removed": 0,
    "unsupported": 1,
    "deprecated": 2,
    "current": 3,
    "maintained": 4,
    "unidentified": 5,
}


class ClientReplacementPayload(TypedDict):
    id: str
    name: str
    package: str


class ClientMigrationRowPayload(TypedDict):
    label: str
    old: str
    new: str


class ClientLibraryItemPayload(TypedDict):
    id: str
    name: str
    package: str
    language: ClientLanguage | None
    version: str
    status: ClientStatus | str
    unsupported_from: date | None
    removed_in: str | None
    replacement: ClientReplacementPayload | None
    guide_url: str | None
    last_seen_at: datetime


class ClientNoticePayload(TypedDict):
    client_id: str
    client_name: str
    package: str
    replacement: ClientReplacementPayload | None
    status: ClientStatus
    unsupported_from: date | None
    removed_in: str | None
    guide_url: str | None
    import_notice: str
    migration: list[ClientMigrationRowPayload]
    rollback_pin: str | None


class ClientRegistryItemPayload(TypedDict):
    id: str
    name: str
    package: str
    language: ClientLanguage
    status: ClientStatus
    import_patterns: list[str]
    unsupported_from: date | None
    removed_in: str | None
    guide_url: str | None
    replacement_id: str | None


class ClientLibrariesPayload(TypedDict):
    window_days: int
    clients: list[ClientLibraryItemPayload]
    notice: ClientNoticePayload | None
    registry: list[ClientRegistryItemPayload]


def _replacement_payload(
    spec: ClientSpec, specs_by_id: dict[str, ClientSpec]
) -> ClientReplacementPayload | None:
    if not spec.replacement_id:
        return None
    replacement = specs_by_id.get(spec.replacement_id)
    if replacement is None:
        return None
    return {
        "id": replacement.id,
        "name": replacement.name,
        "package": replacement.package,
    }


def _registry_payload(
    specs: tuple[ClientSpec, ...], today: date
) -> list[ClientRegistryItemPayload]:
    return [
        {
            "id": spec.id,
            "name": spec.name,
            "package": spec.package,
            "language": spec.language,
            "status": status(spec, today),
            "import_patterns": list(spec.import_patterns),
            "unsupported_from": spec.unsupported_from,
            "removed_in": spec.removed_in,
            "guide_url": spec.guide_url,
            "replacement_id": spec.replacement_id,
        }
        for spec in specs
    ]


def client_libraries_for(
    workspace: Workspace | None,
    today: date | None = None,
    *,
    now: datetime | None = None,
) -> ClientLibrariesPayload:
    """Return clients seen in the last 30 days, active notice, and full registry."""
    reference_now = now if now is not None else timezone.now()
    effective_today = today if today is not None else reference_now.date()
    specs = client_registry.registry()
    specs_by_id = client_registry.registry_by_id(specs)

    registry_items = _registry_payload(specs, effective_today)
    if workspace is None:
        return {
            "window_days": WINDOW_DAYS,
            "clients": [],
            "notice": None,
            "registry": registry_items,
        }

    cutoff = reference_now - timedelta(days=WINDOW_DAYS)
    rows = list(
        ClientUsage.objects.filter(
            workspace=workspace,
            last_seen_at__gte=cutoff,
        )
        .order_by("client_id", "-last_seen_at", "-version", "-id")
        .distinct("client_id")
    )

    clients: list[ClientLibraryItemPayload] = []
    notice_candidates: list[ClientSpec] = []

    for row in rows:
        client_id = row.client_id
        if client_id == UNIDENTIFIED_CLIENT_ID:
            clients.append(
                {
                    "id": UNIDENTIFIED_CLIENT_ID,
                    "name": UNIDENTIFIED_CLIENT_NAME,
                    "package": "",
                    "language": None,
                    "version": "",
                    "status": "unidentified",
                    "unsupported_from": None,
                    "removed_in": None,
                    "replacement": None,
                    "guide_url": None,
                    "last_seen_at": row.last_seen_at,
                }
            )
            continue

        spec = specs_by_id.get(client_id)
        if spec is None:
            continue

        client_status = status(spec, effective_today)
        if client_status in _NOTICE_STATUSES:
            notice_candidates.append(spec)

        clients.append(
            {
                "id": spec.id,
                "name": spec.name,
                "package": spec.package,
                "language": spec.language,
                "version": row.version,
                "status": client_status,
                "unsupported_from": spec.unsupported_from,
                "removed_in": spec.removed_in,
                "replacement": _replacement_payload(spec, specs_by_id),
                "guide_url": spec.guide_url,
                "last_seen_at": row.last_seen_at,
            }
        )

    clients.sort(
        key=lambda item: (
            _STATUS_SORT_RANK.get(item["status"], 99),
            -item["last_seen_at"].timestamp(),
            item["id"],
        )
    )

    notice: ClientNoticePayload | None = None
    if notice_candidates:
        primary = min(
            notice_candidates,
            key=lambda spec: (
                _STATUS_SORT_RANK.get(status(spec, effective_today), 99),
                spec.unsupported_from or date.max,
                spec.id,
            ),
        )
        notice = {
            "client_id": primary.id,
            "client_name": primary.name,
            "package": primary.package,
            "replacement": _replacement_payload(primary, specs_by_id),
            "status": status(primary, effective_today),
            "unsupported_from": primary.unsupported_from,
            "removed_in": primary.removed_in,
            "guide_url": primary.guide_url,
            "import_notice": format_import_notice(primary),
            "migration": [
                {"label": row.label, "old": row.old, "new": row.new}
                for row in primary.migration
            ],
            "rollback_pin": primary.rollback_pin,
        }

    return {
        "window_days": WINDOW_DAYS,
        "clients": clients,
        "notice": notice,
        "registry": registry_items,
    }
