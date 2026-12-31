"""Publishing organization environment releases and installing them by version.

Versions are numbered per (organization, environment name) in the order the releases were
sealed: the first release under a name is version 1. Publishing makes one version visible to
every member of the organization and freezes it. Installing pins one exact version into a
workspace; each version is its own install, so several versions can sit side by side.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from simulate.models import HarnessEnvironmentRelease
from simulate.models.harness_release import PUBLISHED_VISIBILITIES, ReleaseVisibility
from simulate.models.harness_release_publishing import HarnessEnvironmentInstall
from simulate.services.harness_releases import base_suite_of, serialize_releases


class PublishingError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _organization_releases(organization):
    return HarnessEnvironmentRelease.no_workspace_objects.filter(
        organization=organization, deleted=False
    )


def _numbered(organization, name: str) -> list[tuple[int, HarnessEnvironmentRelease]]:
    releases = (
        _organization_releases(organization)
        .filter(name=name)
        .order_by("created_at", "id")
    )
    return list(enumerate(releases, start=1))


def version_number_of(release: HarnessEnvironmentRelease) -> int:
    for number, one in _numbered(release.organization, release.name):
        if one.id == release.id:
            return number
    raise PublishingError("release not found", 404)


def _serialize(release, number: int) -> dict[str, Any]:
    return {
        "release_id": str(release.id),
        "name": release.name,
        "version": number,
        "digest": release.digest,
        "visibility": release.visibility,
        "published": release.visibility in PUBLISHED_VISIBILITIES,
        "published_at": release.published_at.isoformat()
        if release.published_at
        else None,
        "published_by": str(release.published_by_id)
        if release.published_by_id
        else None,
        "created_at": release.created_at.isoformat() if release.created_at else None,
    }


def _serialize_install(
    install: HarnessEnvironmentInstall,
    release_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if release_payload is None:
        serialized = serialize_releases(
            install.organization, [install.release], install.workspace
        )
        release_payload = serialized[0] if serialized else None
    suites = (release_payload or {}).get("suites") or []
    return {
        "id": str(install.id),
        "release_id": str(install.release_id),
        "name": install.name,
        "version": install.version_number,
        "digest": install.release.digest,
        "workspace_id": str(install.workspace_id),
        "installed_by": str(install.installed_by_id)
        if install.installed_by_id
        else None,
        "created_at": install.created_at.isoformat() if install.created_at else None,
        "can_run": base_suite_of(suites) is not None,
        "release": release_payload,
    }


def publish_release(
    organization, release_id, user, *, administers: Callable[[Any], bool]
) -> dict[str, Any]:
    """Publish one organization release to the organization. System releases are refused and
    a release already published is left exactly as it is. A release built in a workspace is
    published by someone who `administers` that workspace."""
    with transaction.atomic():
        release = (
            HarnessEnvironmentRelease.no_workspace_objects.select_for_update()
            .filter(id=release_id, deleted=False)
            .first()
        )
        if release is None:
            raise PublishingError("release not found", 404)
        if release.organization_id is None:
            raise PublishingError("A system release cannot be published.", 400)
        if release.organization_id != organization.id:
            raise PublishingError("release not found", 404)
        if release.visibility in PUBLISHED_VISIBILITIES:
            raise PublishingError(
                "This version is already published and cannot be changed.", 409
            )
        if release.workspace is not None and not administers(release.workspace):
            raise PublishingError("release not found", 404)
        release.visibility = ReleaseVisibility.ORGANIZATION
        release.published_at = timezone.now()
        release.published_by = user
        release.save(update_fields=["visibility", "published_at", "published_by"])
    return _serialize(release, version_number_of(release))


def list_versions(
    organization,
    name: str,
    *,
    include_private: bool,
    administers: Callable[[Any], bool],
) -> list[dict]:
    """Every version of the organization's environment `name`. Members see the published
    versions; workspace admins also see the private ones they can publish: those built in a
    workspace they administer and those built outside any workspace."""
    publishable: dict[Any, bool] = {None: include_private}

    def listed(release) -> bool:
        if release.visibility in PUBLISHED_VISIBILITIES:
            return True
        built_in = release.workspace_id
        if built_in not in publishable:
            publishable[built_in] = include_private and administers(release.workspace)
        return publishable[built_in]

    return [
        _serialize(release, number)
        for number, release in _numbered(organization, name)
        if listed(release)
    ]


def install_version(organization, workspace, name: str, version: int, user) -> dict:
    """Pin exactly `version` of `name` into `workspace`. Installing the same version again
    returns the existing install."""
    numbered = dict(_numbered(organization, name))
    release = numbered.get(version)
    if release is None or release.visibility not in PUBLISHED_VISIBILITIES:
        raise PublishingError("published version not found", 404)
    existing = HarnessEnvironmentInstall.no_workspace_objects.filter(
        workspace=workspace, release=release, deleted=False
    ).first()
    if existing is not None:
        return {**_serialize_install(existing), "created": False}
    try:
        with transaction.atomic():
            install = HarnessEnvironmentInstall.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                release=release,
                name=release.name,
                version_number=version,
                installed_by=user,
            )
    except IntegrityError:
        install = HarnessEnvironmentInstall.no_workspace_objects.get(
            workspace=workspace, release=release, deleted=False
        )
        return {**_serialize_install(install), "created": False}
    return {**_serialize_install(install), "created": True}


def list_installs(organization, workspace, name: str = "") -> list[dict]:
    qs = (
        HarnessEnvironmentInstall.no_workspace_objects.filter(
            organization=organization, workspace=workspace, deleted=False
        )
        .select_related("release", "release__parent")
        .order_by("name", "version_number")
    )
    if name:
        qs = qs.filter(name=name)
    installs = list(qs)
    unique_releases = list({one.release_id: one.release for one in installs}.values())
    by_release_id = {
        item["id"]: item
        for item in serialize_releases(organization, unique_releases, workspace)
    }
    return [
        _serialize_install(one, by_release_id.get(str(one.release_id)))
        for one in installs
    ]
