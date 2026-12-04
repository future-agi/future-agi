"""Read-only selectors for per-workspace API client usage and lifecycle notices."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from django.utils import timezone

from accounts import client_registry
from accounts.client_registry import (
    UNIDENTIFIED_CLIENT_ID,
    UNIDENTIFIED_CLIENT_NAME,
    ClientSpec,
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


def _replacement_payload(
    spec: ClientSpec, specs_by_id: dict[str, ClientSpec]
) -> dict[str, str] | None:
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
) -> list[dict[str, Any]]:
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
) -> dict[str, Any]:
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
        ).order_by("-last_seen_at", "-version", "-id")
    )

    latest_by_client: dict[str, ClientUsage] = {}
    for row in rows:
        if row.client_id not in latest_by_client:
            latest_by_client[row.client_id] = row

    clients: list[dict[str, Any]] = []
    notice_candidates: list[ClientSpec] = []

    for client_id, row in latest_by_client.items():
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

    notice: dict[str, Any] | None = None
    if notice_candidates:
        primary = min(
            notice_candidates,
            key=lambda spec: (spec.unsupported_from or date.max, spec.id),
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
