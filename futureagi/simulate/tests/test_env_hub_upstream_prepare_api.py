"""Tests for POST /simulate/api/hub/environments/{handle}/{name}/prepare/ and serializers."""

from __future__ import annotations

import hashlib
from typing import Any
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import include, path, resolve
from django.utils import timezone
from rest_framework.test import APIClient

from datetime import timedelta

from accounts.models.organization import Organization
from accounts.models.user import User
from omega_hub.models import Publisher
from rest_framework import serializers as drf_serializers
from simulate import urls_env_hub_upstream
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.serializers.env_hub_upstream import (
    UpstreamPrepareErrorResponseSerializer,
    UpstreamPrepareRequestSerializer,
    UpstreamPrepareResponseSerializer,
    normalize_and_validate_handle,
    validate_environment_name,
)
from simulate.services.env_hub.importers import register_materializer
from simulate.services.env_hub.importers.materialize import (
    SandboxMaterializer,
    deterministic_workflow_id,
)

pytestmark = pytest.mark.django_db

# Self-contained test URLConf mounting urls_env_hub_upstream without editing simulate/urls.py.
urlpatterns = [
    path("simulate/", include(urls_env_hub_upstream.urlpatterns)),
]

VALID_SHA = "c" * 40


def _prepare_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/prepare/"


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _auth_client() -> APIClient:
    user, _ = User.objects.get_or_create(
        email="prepare-caller@example.com",
        defaults={"name": "Prepare Caller", "is_active": True},
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _make_publisher(handle: str = "upstream") -> tuple[Organization, Publisher]:
    org, _ = Organization.objects.get_or_create(name=f"Org-{handle}")
    pub, _ = Publisher.objects.get_or_create(
        handle=handle,
        defaults={
            "kind": Publisher.Kind.ORGANIZATION,
            "owner_org": org,
            "display_name": f"Publisher {handle}",
            "tier": Publisher.Tier.VERIFIED,
        },
    )
    return org, pub


def _make_entry_and_version(
    *,
    handle: str = "upstream",
    name: str = "harbor-env-one",
    visibility: EnvHubVisibility = EnvHubVisibility.PUBLIC,
    entry_status: EnvHubEntryStatus = EnvHubEntryStatus.LISTED,
    version_str: str = "1.0.0",
    certified: bool = False,
    byo_only: bool = False,
    license_spdx: str = "Apache-2.0",
) -> tuple[EnvHubEntry, EnvHubVersion]:
    org, pub = _make_publisher(handle)
    now = timezone.now()
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name=name,
        visibility=visibility,
        owner_org=org if visibility == EnvHubVisibility.PRIVATE else None,
        title=f"Title {name}",
        summary="Summary",
        status=entry_status,
    )
    version = EnvHubVersion.objects.create(
        entry=entry,
        version=version_str,
        semver_key="000001.000000.000000",
        package_digest=_digest(f"pkg-{name}") if not byo_only else "",
        environment_digest=_digest(f"env-{name}") if certified else "",
        suite_digest=_digest(f"suite-{name}") if certified else "",
        object_key=(
            f"harness-releases/env-hub/{name}.tar.gz"
            if certified and not byo_only
            else ""
        ),
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx=license_spdx,
        commercial_safe=not byo_only,
        byo_only=byo_only,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=(
            EnvHubCertification.CERTIFIED if certified else EnvHubCertification.NONE
        ),
        certified_at=now if certified else None,
        published_at=now,
    )
    entry.latest_version = version
    entry.save(update_fields=["latest_version"])
    return entry, version


def test_prepare_request_serializer_strict_validation() -> None:
    ok = UpstreamPrepareRequestSerializer(data={"version": "1.2.3"})
    assert ok.is_valid(), ok.errors
    assert ok.validated_data == {"version": "1.2.3"}

    empty_ok = UpstreamPrepareRequestSerializer(data={})
    assert empty_ok.is_valid(), empty_ok.errors

    assert normalize_and_validate_handle("@upstream") == "upstream"
    with pytest.raises(drf_serializers.ValidationError):
        normalize_and_validate_handle("UPPER_BAD")

    assert validate_environment_name("harbor-demo") == "harbor-demo"
    with pytest.raises(drf_serializers.ValidationError):
        validate_environment_name("ab")

    bad_version = UpstreamPrepareRequestSerializer(data={"version": "v1.0"})
    assert not bad_version.is_valid()
    assert "version" in bad_version.errors

    # Duplicate path params or unknown fields in body are rejected.
    dup_field = UpstreamPrepareRequestSerializer(data={"handle": "upstream"})
    assert not dup_field.is_valid()
    assert "handle" in dup_field.errors

    unknown_field = UpstreamPrepareRequestSerializer(data={"unexpected": "x"})
    assert not unknown_field.is_valid()
    assert "unexpected" in unknown_field.errors

    err_ser = UpstreamPrepareErrorResponseSerializer(
        data={
            "message": "BYO only",
            "code": "BYO_ONLY",
            "statusCode": 409,
            "hint": "Import locally",
            "cli_command": "alk env import hf://datasets/a/b@" + VALID_SHA,
            "license_spdx": "CC-BY-NC-4.0",
        }
    )
    assert err_ser.is_valid(), err_ser.errors


@override_settings(ROOT_URLCONF=__name__)
def test_urls_env_hub_upstream_resolves_prepare_endpoint() -> None:
    match = resolve(_prepare_url("upstream", "harbor-demo"))
    assert match.url_name == "env-hub-upstream-prepare"


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=False,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_404_when_feature_flags_disabled() -> None:
    client = APIClient()
    response = client.post(_prepare_url("upstream", "harbor-demo"), {}, format="json")
    assert response.status_code == 404


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_requires_authentication() -> None:
    _entry, version = _make_entry_and_version(name="harbor-auth-check", certified=False)
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-auth-check",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        pointer_version=version,
        upstream_license_spdx="Apache-2.0",
    )
    anon_client = APIClient()
    resp = anon_client.post(
        _prepare_url("upstream", "harbor-auth-check"), {}, format="json"
    )
    assert resp.status_code in (401, 403)


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_200_idempotently_when_already_sealed() -> None:
    _entry, version = _make_entry_and_version(
        name="harbor-sealed",
        certified=True,
    )
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-sealed",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.SEALED,
        sealed_version=version,
        upstream_license_spdx="Apache-2.0",
    )
    client = _auth_client()
    resp1 = client.post(_prepare_url("upstream", "harbor-sealed"), {}, format="json")
    resp2 = client.post(_prepare_url("upstream", "harbor-sealed"), {}, format="json")

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    data = resp1.json()
    assert data["status"] == "sealed"
    assert data["version"] == "1.0.0"
    assert data["package_digest"] == version.package_digest
    assert data["pin_id"] == str(pin.id)
    assert UpstreamPrepareResponseSerializer(data=data).is_valid()


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_202_and_triggers_tier2_pull_through_materialization() -> None:
    _entry, version = _make_entry_and_version(name="harbor-t2-ptr", certified=False)
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-t2-ptr",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        pointer_version=version,
        upstream_license_spdx="Apache-2.0",
    )

    started: list[str] = []
    fake_materializer = SandboxMaterializer(
        workflow_starter=lambda _p, wf: (started.append(wf) or wf)
    )
    register_materializer(fake_materializer)
    try:
        client = _auth_client()
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            resp1 = client.post(
                _prepare_url("upstream", "harbor-t2-ptr"), {}, format="json"
            )
            resp2 = client.post(
                _prepare_url("upstream", "harbor-t2-ptr"), {}, format="json"
            )
    finally:
        register_materializer(None)

    assert resp1.status_code == 202
    assert resp2.status_code == 202
    body = resp1.json()
    assert body["status"] == "materializing"
    assert body["workflow_id"] == deterministic_workflow_id(pin)
    assert body["poll_after_seconds"] == 5
    assert len(started) == 1
    assert UpstreamPrepareResponseSerializer(data=body).is_valid()


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_409_byo_only_for_tier3_with_zero_server_fetch() -> None:
    _entry, version = _make_entry_and_version(
        name="harbor-byo-nc",
        certified=False,
        byo_only=True,
        license_spdx="CC-BY-NC-4.0",
    )
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-byo-nc",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.BYO,
        state=UpstreamPinState.POINTER,
        pointer_version=version,
        upstream_license_spdx="CC-BY-NC-4.0",
    )

    fetch_called = False

    class _BoomMaterializer:
        def request(self, pin: Any) -> str:
            nonlocal fetch_called
            fetch_called = True
            raise AssertionError("Tier 3 BYO must NEVER trigger materializer.request()")

    register_materializer(_BoomMaterializer())
    try:
        client = _auth_client()
        resp = client.post(_prepare_url("upstream", "harbor-byo-nc"), {}, format="json")
    finally:
        register_materializer(None)

    assert resp.status_code == 409
    assert fetch_called is False
    data = resp.json()
    assert data["code"] == "BYO_ONLY"
    assert "alk env import" in data["hint"]
    assert "fi alk" not in data["hint"]


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_410_for_tombstoned_and_removed() -> None:
    _entry, version = _make_entry_and_version(name="harbor-tomb", certified=False)
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-tomb",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.TOMBSTONED,
        tombstone_reason="Upstream repo deleted.",
        pointer_version=version,
    )
    _make_entry_and_version(
        name="harbor-removed",
        entry_status=EnvHubEntryStatus.REMOVED,
        certified=False,
    )

    client = _auth_client()
    tomb_resp = client.post(_prepare_url("upstream", "harbor-tomb"), {}, format="json")
    removed_resp = client.post(
        _prepare_url("upstream", "harbor-removed"), {}, format="json"
    )
    assert tomb_resp.status_code == 410
    assert removed_resp.status_code == 410


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_tombstoned_tier2_sealed_returns_410_without_bumping_last_used_at() -> None:
    _entry, version = _make_entry_and_version(
        name="harbor-t2-tomb-sealed", certified=True
    )
    old_used = timezone.now() - timedelta(days=20)
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-t2-tomb-sealed",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.SEALED,
        sealed_version=version,
        tombstoned_at=timezone.now() - timedelta(days=5),
        tombstone_reason="upstream_gone",
        last_used_at=old_used,
        upstream_license_spdx="Apache-2.0",
    )

    client = _auth_client()
    resp = client.post(
        _prepare_url("upstream", "harbor-t2-tomb-sealed"), {}, format="json"
    )
    assert resp.status_code == 410
    assert resp.json()["code"] == "UPSTREAM_GONE"

    pin.refresh_from_db()
    assert pin.last_used_at == old_used


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_501_on_oss_for_unsealed_tier2() -> None:
    _entry, version = _make_entry_and_version(name="harbor-oss-t2", certified=False)
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-oss-t2",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        pointer_version=version,
        upstream_license_spdx="Apache-2.0",
    )

    register_materializer(None)
    client = _auth_client()
    with patch(
        "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
        return_value=True,
    ):
        resp = client.post(_prepare_url("upstream", "harbor-oss-t2"), {}, format="json")

    assert resp.status_code == 501
    assert resp.json()["code"] == "MATERIALIZATION_UNAVAILABLE"


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_returns_404_for_unknown_and_private_entries() -> None:
    _make_entry_and_version(
        handle="secretorg",
        name="private-only-env",
        visibility=EnvHubVisibility.PRIVATE,
        certified=True,
    )
    client = _auth_client()

    unknown_resp = client.post(
        _prepare_url("upstream", "does-not-exist"), {}, format="json"
    )
    private_resp = client.post(
        _prepare_url("secretorg", "private-only-env"), {}, format="json"
    )
    assert unknown_resp.status_code == 404
    assert private_resp.status_code == 404
    assert unknown_resp.json()["code"] == private_resp.json()["code"]


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=False,
    ENV_HUB_UPSTREAM_IMPORT=True,
)
def test_prepare_get_returns_404_when_feature_flags_disabled() -> None:
    client = _auth_client()
    response = client.get(_prepare_url("upstream", "harbor-demo"))
    assert response.status_code == 404


@override_settings(
    ROOT_URLCONF=__name__,
    ENV_HUB_PUBLIC_API=True,
    ENV_HUB_UPSTREAM_IMPORT=True,
    ENV_HUB_UPSTREAM_STALE_SECONDS=60,
)
def test_prepare_get_is_read_only_reports_failed_and_stale_without_dispatch() -> None:
    _entry, version = _make_entry_and_version(
        name="harbor-get-status",
        certified=False,
    )
    old_used = timezone.now() - timedelta(days=2)
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/harbor-get-status",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.FAILED,
        pointer_version=version,
        upstream_license_spdx="Apache-2.0",
        last_used_at=old_used,
        materialize_attempts=1,
        prepare_started_at=timezone.now() - timedelta(minutes=5),
        last_error_code="MATERIALIZATION_FAILED",
        last_error_message="Sandbox failed cleanly",
    )

    dispatched: list[str] = []
    register_materializer(
        SandboxMaterializer(
            workflow_starter=lambda p, wf: (dispatched.append(wf) or wf)
        )
    )
    try:
        client = _auth_client()
        # 1. GET on FAILED pin returns failed status + error without dispatching or mutating DB.
        resp_failed = client.get(_prepare_url("upstream", "harbor-get-status"))
        assert resp_failed.status_code == 200, resp_failed.data
        body_failed = resp_failed.json()
        ser_failed = UpstreamPrepareResponseSerializer(data=body_failed)
        assert ser_failed.is_valid(), ser_failed.errors
        assert body_failed["status"] == "failed"
        assert body_failed["error_code"] == "MATERIALIZATION_FAILED"
        assert body_failed["error_message"] == "Sandbox failed cleanly"
        assert body_failed["stale"] is False
        assert body_failed["poll_after_seconds"] is None
        assert dispatched == []

        pin.refresh_from_db()
        assert pin.last_used_at == old_used
        assert pin.materialize_attempts == 1
        assert pin.state == UpstreamPinState.FAILED

        # 2. GET on stale MATERIALIZING pin returns stale=True without mutating DB.
        stale_started = timezone.now() - timedelta(seconds=120)
        EnvHubUpstreamPin.objects.filter(pk=pin.pk).update(
            state=UpstreamPinState.MATERIALIZING,
            prepare_started_at=stale_started,
            last_error_code="",
            last_error_message="",
        )
        resp_stale = client.get(_prepare_url("upstream", "harbor-get-status"))
        assert resp_stale.status_code == 200, resp_stale.data
        body_stale = resp_stale.json()
        ser_stale = UpstreamPrepareResponseSerializer(data=body_stale)
        assert ser_stale.is_valid(), ser_stale.errors
        assert body_stale["status"] == "materializing"
        assert body_stale["stale"] is True
        assert body_stale["poll_after_seconds"] is None
        assert dispatched == []

        pin.refresh_from_db()
        assert pin.last_used_at == old_used
        assert pin.materialize_attempts == 1
    finally:
        register_materializer(None)
