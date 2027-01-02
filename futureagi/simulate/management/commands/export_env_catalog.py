"""Export the public Environment Hub catalogue to a deterministic JSON file."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db.models import Prefetch

from simulate.models.env_hub import EnvHubEvalCard, EnvHubReplay, EnvHubVersion
from simulate.selectors.env_hub import is_public_version, public_latest_versions
from simulate.serializers.env_hub import (
    CatalogDocument,
    CatalogValidationError,
    serialize_catalog,
)
from simulate.services.env_hub.preview import PreviewValidationError

EMPTY_CATALOG_GENERATED_AT = datetime(1970, 1, 1, 0, 0, 0, tzinfo=UTC)

_DEFERRED_EXPORT_FIELDS: tuple[str, ...] = (
    "certification_report",
    "parent_version__preview",
    "parent_version__certification_report",
)


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _deterministic_generated_at(versions: Sequence[EnvHubVersion]) -> datetime:
    latest: datetime | None = None
    for version in versions:
        candidates: list[datetime | None] = [
            version.published_at,
            version.certified_at,
            version.updated_at,
            version.entry.updated_at,
            version.entry.publisher.updated_at,
        ]
        if (
            version.environment_release_id is not None
            and version.environment_release is not None
            and not version.environment_release.deleted
        ):
            candidates.append(version.environment_release.updated_at)
        if (
            version.suite_release_id is not None
            and version.suite_release is not None
            and not version.suite_release.deleted
        ):
            candidates.append(version.suite_release.updated_at)
        if version.parent_version_id is not None and is_public_version(
            version.parent_version
        ):
            parent_version = version.parent_version
            assert parent_version is not None
            candidates.append(parent_version.updated_at)
            candidates.append(parent_version.entry.updated_at)
            candidates.append(parent_version.entry.publisher.updated_at)

        prefetched = getattr(version, "_prefetched_objects_cache", {})
        for card in prefetched.get("eval_cards", ()):
            candidates.append(card.published_at)
            candidates.append(card.updated_at)
        for replay in prefetched.get("replays", ()):
            candidates.append(replay.published_at)
            candidates.append(replay.updated_at)

        for candidate in candidates:
            if candidate is None:
                continue
            normalized = _normalize_utc(candidate)
            if latest is None or normalized > latest:
                latest = normalized

    return latest if latest is not None else EMPTY_CATALOG_GENERATED_AT


def build_public_catalog() -> CatalogDocument:
    """Read public latest versions and serialize a validated `futureagi.env-catalog.v1` document."""
    queryset = (
        public_latest_versions(include_preview=True)
        .defer(*_DEFERRED_EXPORT_FIELDS)
        .prefetch_related(
            Prefetch(
                "eval_cards",
                queryset=EnvHubEvalCard.no_workspace_objects.filter(
                    published_at__isnull=False,
                    withdrawn_at__isnull=True,
                ).order_by("-published_at", "id"),
            ),
            Prefetch(
                "replays",
                queryset=EnvHubReplay.no_workspace_objects.filter(
                    published_at__isnull=False,
                    withdrawn_at__isnull=True,
                ).order_by("-published_at", "id"),
            ),
        )
    )
    versions = sorted(
        queryset,
        key=lambda version: (
            version.entry.publisher.handle,
            version.entry.name,
        ),
    )
    generated_at = _deterministic_generated_at(versions)
    return serialize_catalog(
        versions,
        include_preview=True,
        generated_at=generated_at,
        validate=True,
    )


def render_catalog_json(document: CatalogDocument) -> str:
    """Render a catalog document as canonical UTF-8 JSON with sorted keys."""
    return (
        json.dumps(
            document,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )


def export_public_catalog(out_path: Path) -> CatalogDocument:
    """Build, validate, and write the deterministic public catalog JSON to `out_path`."""
    document = build_public_catalog()
    rendered = render_catalog_json(document)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    return document


class Command(BaseCommand):
    help = (
        "Export the public Environment Hub catalog as deterministic "
        "futureagi.env-catalog.v1 JSON without writing to the database."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--out",
            type=Path,
            required=True,
            help="Destination file path for the exported catalog JSON.",
        )

    def handle(self, *args: object, **options: object) -> None:
        raw_out = options.get("out")
        if isinstance(raw_out, Path):
            out_path = raw_out
        elif isinstance(raw_out, str) and raw_out.strip():
            out_path = Path(raw_out)
        else:
            raise CommandError("--out must be a non-empty file path.")
        try:
            document = export_public_catalog(out_path)
        except (OSError, CatalogValidationError, PreviewValidationError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"Exported {len(document['entries'])} environment(s) to {out_path}."
        )


__all__ = [
    "EMPTY_CATALOG_GENERATED_AT",
    "Command",
    "build_public_catalog",
    "export_public_catalog",
    "render_catalog_json",
]
