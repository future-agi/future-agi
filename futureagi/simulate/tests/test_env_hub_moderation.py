"""Tests for PF-32 Environment Hub review, moderation, reporting, and community catalogue."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from omega_hub.models import AuditEvent, BlockedDigest, Publisher
from omega_hub.permissions import is_maintainer, maintainer_permission
from omega_hub.services import blocklist
from omega_hub.services import tokens as hub_tokens
from omega_hub.services.refs import semver_key
from omega_hub.throttles import HubReportWriteThrottle
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubReviewStatus,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import (
    entry_for_maintainer_moderation,
    public_entry_for_report,
    public_moderation_category,
    public_versions,
    submission_for_maintainer,
)
from simulate.serializers.env_hub import (
    EnvHubModerationAction,
    EnvHubModerationResponseSerializer,
    EnvHubPublicNoticeGoneResponseSerializer,
    EnvHubReviewDecision,
    EnvHubReviewResponseSerializer,
    EnvHubSubmissionStatusResponseSerializer,
    validate_catalog_entry,
)
from simulate.serializers.harness_release import HarnessCatalogueListResponseSerializer
from simulate.services import harness_releases, harness_storage
from simulate.services.env_hub.packages import PackageErrorCode
from simulate.services.env_hub.publishing import (
    EnvHubAuditAction,
    EnvHubAuditTarget,
    PublishErrorCode,
    publish_version,
)
from simulate.services.harness_catalogue import (
    CatalogueSourceKind,
    _build_facets,
)
from simulate.tests.test_env_hub_packages import (
    SUBMISSIONS_URL,
    _create_org_api_key_client,
    _pack_with_lock,
    _python_wheel_files,
    _upload_file,
)
from simulate.tests.test_env_hub_private_api import _create_sealed_release_pair
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

CATALOGUE_URL = "/simulate/api/harness-releases/catalogue/"
CATALOGUE_INTEREST_URL = "/simulate/api/harness-releases/catalogue/interest/"
PUBLIC_BASE_URL = "/simulate/api/hub/public/environments/"
SQL_WRITE_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP)\b",
    re.IGNORECASE,
)


def _submission_url(submission_id: uuid.UUID | str) -> str:
    return f"/simulate/api/hub/submissions/{submission_id}/"


def _review_url(submission_id: uuid.UUID | str) -> str:
    return f"/simulate/api/hub/submissions/{submission_id}/review/"


def _moderate_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/moderate/"


def _pull_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/pull/"


def _fork_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/fork/"


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


@contextmanager
def _assert_no_sql_writes() -> Iterator[CaptureQueriesContext]:
    with CaptureQueriesContext(connection) as captured:
        yield captured
    write_queries = [
        query["sql"]
        for query in captured.captured_queries
        if SQL_WRITE_PATTERN.search(query["sql"])
    ]
    assert write_queries == [], f"Public GET executed write SQL: {write_queries}"


@pytest.fixture(autouse=True)
def _clear_throttle_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def release_archive_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    store: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", store.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", store.__getitem__)
    monkeypatch.setattr(
        harness_releases,
        "upload_release_archive",
        lambda object_key, body: store.__setitem__(object_key, body),
    )
    monkeypatch.setattr(
        harness_releases,
        "download_release_archive",
        lambda object_key: store[object_key],
    )
    return store


@pytest.fixture
def presign_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, timedelta]]:
    calls: list[tuple[str, timedelta]] = []

    def _fake_presign(key: str, *, expires: timedelta = timedelta(seconds=600)) -> str:
        calls.append((key, expires))
        return (
            f"https://signed.storage.test/{key}?expires={int(expires.total_seconds())}"
        )

    monkeypatch.setattr(harness_storage, "presigned_private_url", _fake_presign)
    return calls


def _create_org_and_workspace(prefix: str) -> tuple[Organization, Workspace]:
    org = Organization.objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:6]}",
        display_name=f"{prefix} Org",
    )
    ws = Workspace.objects.create(
        organization=org,
        name="Default",
        is_default=True,
    )
    return org, ws


def _create_publisher(
    organization: Organization,
    *,
    handle: str,
    tier: str = Publisher.Tier.COMMUNITY.value,
    display_name: str | None = None,
    suspended_at: Any = None,
) -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION.value,
        owner_org=organization,
        display_name=display_name or f"{handle.title()} Labs",
        tier=tier,
        website=f"https://{handle}.example.com",
        suspended_at=suspended_at,
    )


def _make_maintainer(
    maintainer_org: Organization,
    maintainer_ws: Workspace,
    *,
    prefix: str = "hub-maint",
) -> tuple[Any, APIClient]:
    user = _make_workspace_user(
        maintainer_org,
        maintainer_ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix=prefix,
    )
    user.user_permissions.add(maintainer_permission())
    return user, _jwt_client(user, maintainer_org, maintainer_ws)


def _hub_token_client(user: Any, publisher: Publisher) -> APIClient:
    _, plaintext = hub_tokens.create_token(user, publisher, "mod-test-token")
    client = APIClient()
    client.credentials(HTTP_X_OMEGA_HUB_TOKEN=plaintext)
    return client


def _create_community_version(
    publisher: Publisher,
    *,
    name: str,
    version: str = "1.0.0",
    visibility: str = EnvHubVisibility.PUBLIC.value,
    owner_org: Organization | None = None,
    owner_workspace: Workspace | None = None,
    status_value: str = EnvHubEntryStatus.LISTED.value,
    certification_status: str = EnvHubCertification.CERTIFIED.value,
    review_status: str = EnvHubReviewStatus.PENDING.value,
    environment_release: HarnessEnvironmentRelease | None = None,
    suite_release: HarnessSuiteRelease | None = None,
    public_suite_release: HarnessSuiteRelease | None = None,
    publish: bool = False,
    title: str | None = None,
    summary: str = "Community RL environment.",
    license_spdx: str = "Apache-2.0",
    license_notice: str = "Copyright Community Labs. Licensed under Apache-2.0.",
    data_licenses: list[dict[str, str]] | None = None,
) -> tuple[EnvHubEntry, EnvHubVersion]:
    entry, _ = EnvHubEntry.no_workspace_objects.get_or_create(
        publisher=publisher,
        name=name,
        defaults={
            "visibility": visibility,
            "owner_org": (
                owner_org if visibility == EnvHubVisibility.PRIVATE.value else None
            ),
            "owner_workspace": (
                owner_workspace
                if visibility == EnvHubVisibility.PRIVATE.value
                else None
            ),
            "title": title or name.replace("-", " ").title(),
            "summary": summary,
            "status": status_value,
        },
    )
    if entry.status != status_value:
        entry.status = status_value
        entry.save(update_fields=["status", "updated_at"])

    is_certified = certification_status == EnvHubCertification.CERTIFIED.value
    env_digest = (
        environment_release.digest
        if environment_release is not None
        else (
            _digest(f"env:{publisher.handle}:{name}:{version}") if is_certified else ""
        )
    )
    suite_digest = (
        suite_release.digest
        if suite_release is not None
        else (
            _digest(f"suite:{publisher.handle}:{name}:{version}")
            if is_certified
            else ""
        )
    )
    ver = EnvHubVersion.no_workspace_objects.create(
        entry=entry,
        version=version,
        semver_key=semver_key(version),
        package_digest=_digest(f"pkg:{publisher.handle}:{name}:{version}"),
        archive_sha256=_digest(f"archive:{publisher.handle}:{name}:{version}"),
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL.value,
        runtime_kind="env_package_world",
        license_spdx=license_spdx,
        license_notice=license_notice,
        data_licenses=(
            data_licenses
            if data_licenses is not None
            else [
                {
                    "scope": "data",
                    "spdx": "CC-BY-4.0",
                    "holder": "Community Dataset Org",
                    "source_url": "https://example.org/dataset",
                    "attribution": "CC-BY-4.0 Community Dataset Org",
                }
            ]
        ),
        commercial_safe=True,
        byo_only=False,
        domain="logistics",
        modalities=["text", "tools"],
        task_count=3,
        split_counts={"train": 2, "test": 1},
        certification_status=certification_status,
        certification_report={
            "static_checks": [
                {"id": f"S{idx}", "status": "passed", "detail": f"S{idx} ok"}
                for idx in range(1, 11)
            ],
            "checks": (
                [
                    {"id": f"C{idx}", "status": "passed", "detail": f"C{idx} ok"}
                    for idx in range(1, 9)
                ]
                if is_certified
                else []
            ),
            "sample": {"checked": 3, "total": 3} if is_certified else {},
        },
        review_status=review_status,
        answer_exposure=EnvHubAnswerExposure.WITHHELD.value,
        withheld_globs=["tests/held/**"],
        preview={
            "tasks": [
                {
                    "id": "train-001",
                    "title": "Train task 1",
                    "split": "train",
                    "instruction": "Solve train-001.",
                    "category": "logistics",
                    "modalities": ["text"],
                    "tools": ["lookup_order"],
                }
            ]
        },
        environment_release=environment_release,
        suite_release=suite_release,
        public_suite_release=public_suite_release,
        environment_digest=env_digest,
        suite_digest=suite_digest,
        certified_at=timezone.now() if is_certified else None,
        published_at=None,
    )
    if publish:
        if ver.review_status == EnvHubReviewStatus.PENDING.value:
            ver.review_status = EnvHubReviewStatus.APPROVED.value
            ver.save(update_fields=["review_status", "updated_at"])
        publish_version(ver)
        entry.refresh_from_db()
        ver.refresh_from_db()
    return entry, ver


# ---------------------------------------------------------------------------
# 1. Feature flag ENV_HUB_PUBLIC_PUBLISH OFF -> 404 on review & R3 moderate
# ---------------------------------------------------------------------------


def test_flag_off_returns_404_for_review_and_public_moderation_actions(
    release_archive_store: dict[str, bytes],
) -> None:
    maint_org, maint_ws = _create_org_and_workspace("FlagMaint")
    pub_org, pub_ws = _create_org_and_workspace("FlagPub")
    pub = _create_publisher(pub_org, handle="flagcomm")

    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=False,
        OMEGA_HUB_MAINTAINER_ORG_ID=str(maint_org.id),
    ):
        _, maint_client = _make_maintainer(maint_org, maint_ws)
        member_client = _member_client(pub_org, pub_ws)

        _, pending_ver = _create_community_version(
            pub,
            name="flag-pending",
            review_status=EnvHubReviewStatus.PENDING.value,
        )
        _create_community_version(
            pub,
            name="flag-listed",
            review_status=EnvHubReviewStatus.APPROVED.value,
            publish=True,
        )

        # POST submissions/{id}/review/ -> 404 when ENV_HUB_PUBLIC_PUBLISH=False
        review_resp = maint_client.post(
            _review_url(pending_ver.id),
            {"decision": EnvHubReviewDecision.APPROVE.value},
            format="json",
        )
        assert review_resp.status_code == status.HTTP_404_NOT_FOUND

        # Valid R3 moderation payloads -> 404 when ENV_HUB_PUBLIC_PUBLISH=False
        for payload in (
            {
                "action": EnvHubModerationAction.QUARANTINE.value,
                "category": "security issue",
                "note": "Internal check",
            },
            {
                "action": EnvHubModerationAction.REMOVE.value,
                "category": "licence issue",
                "note": "Takedown",
            },
            {
                "action": EnvHubModerationAction.RESTORE.value,
                "note": "Cleared",
            },
        ):
            resp = maint_client.post(
                _moderate_url("flagcomm", "flag-listed"),
                payload,
                format="json",
            )
            assert resp.status_code == status.HTTP_404_NOT_FOUND, payload

        report_resp = member_client.post(
            _moderate_url("flagcomm", "flag-listed"),
            {
                "action": EnvHubModerationAction.REPORT.value,
                "category": "breaks Hub rules",
                "note": "Suspicious",
            },
            format="json",
        )
        assert report_resp.status_code == status.HTTP_404_NOT_FOUND

        # yank and unlist remain gated on ENV_HUB_PRIVATE_PUBLISH and keep working
        admin_pub_client = _admin_client(pub_org, pub_ws)
        unlist_resp = admin_pub_client.post(
            _moderate_url("flagcomm", "flag-listed"),
            {"action": EnvHubModerationAction.UNLIST.value, "reason": "Pausing"},
            format="json",
        )
        assert unlist_resp.status_code == status.HTTP_200_OK

    # When ENV_HUB_PRIVATE_PUBLISH=False and ENV_HUB_PUBLIC_PUBLISH=True -> still 404
    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=False,
        ENV_HUB_PUBLIC_PUBLISH=True,
        OMEGA_HUB_MAINTAINER_ORG_ID=str(maint_org.id),
    ):
        assert (
            maint_client.post(
                _review_url(pending_ver.id),
                {"decision": EnvHubReviewDecision.APPROVE.value},
                format="json",
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )


# ---------------------------------------------------------------------------
# 2. Maintainer Review (Flow B12) & Submission Status Page
# ---------------------------------------------------------------------------


def test_review_auth_approve_reject_and_maintainer_submission_status(
    release_archive_store: dict[str, bytes],
) -> None:
    maint_org, maint_ws = _create_org_and_workspace("ReviewMaint")
    author_org, author_ws = _create_org_and_workspace("ReviewAuthor")
    other_org, other_ws = _create_org_and_workspace("ReviewOther")
    author_pub = _create_publisher(author_org, handle="reviewauthor")
    maint_pub = _create_publisher(maint_org, handle="maintpub")

    with override_settings(
        ENV_HUB_PUBLIC_API=True,
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=True,
        OMEGA_HUB_MAINTAINER_ORG_ID=str(maint_org.id),
    ):
        maint_user, maint_client = _make_maintainer(maint_org, maint_ws)
        assert is_maintainer(maint_user) is True

        # Regular org admin WITHOUT hub_maintainer permission -> NOT maintainer
        non_maint_admin_user = _make_workspace_user(
            maint_org,
            maint_ws,
            org_role=OrganizationRoles.ADMIN,
            org_level=Level.ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            prefix="non-maint-admin",
        )
        non_maint_admin_user.is_superuser = True
        non_maint_admin_user.save(update_fields=["is_superuser"])
        assert is_maintainer(non_maint_admin_user) is False
        non_maint_client = _jwt_client(non_maint_admin_user, maint_org, maint_ws)

        other_client = _admin_client(other_org, other_ws)
        anon_client = APIClient()

        env_rel, full_suite, pub_suite = _create_sealed_release_pair(
            organization=author_org,
            workspace=author_ws,
            name="review_env",
            archive_store=release_archive_store,
        )
        entry_approve, ver_approve = _create_community_version(
            author_pub,
            name="review-approve-env",
            environment_release=env_rel,
            suite_release=full_suite,
            public_suite_release=pub_suite,
            review_status=EnvHubReviewStatus.PENDING.value,
        )
        entry_reject, ver_reject = _create_community_version(
            author_pub,
            name="review-reject-env",
            review_status=EnvHubReviewStatus.PENDING.value,
        )
        _, ver_uncertified = _create_community_version(
            author_pub,
            name="review-pending-cert",
            certification_status=EnvHubCertification.PENDING.value,
            review_status=EnvHubReviewStatus.PENDING.value,
        )
        _, ver_private = _create_community_version(
            author_pub,
            name="author-private-env",
            visibility=EnvHubVisibility.PRIVATE.value,
            owner_org=author_org,
            owner_workspace=author_ws,
            review_status=EnvHubReviewStatus.NONE.value,
            publish=True,
        )

        # Selector checks: submission_for_maintainer requires maintainer role & public visibility
        assert submission_for_maintainer(ver_approve.id, non_maint_admin_user) is None
        assert submission_for_maintainer(ver_private.id, maint_user) is None
        assert submission_for_maintainer(ver_approve.id, maint_user) == ver_approve

        # Maintainer GET submission status for another org's public submission -> 200
        status_resp = maint_client.get(_submission_url(ver_approve.id))
        assert status_resp.status_code == status.HTTP_200_OK, status_resp.json()
        status_body = status_resp.json()
        assert EnvHubSubmissionStatusResponseSerializer(data=status_body).is_valid()
        assert status_body["can_review"] is True
        assert status_body["can_moderate"] is True
        assert status_body["review_status"] == EnvHubReviewStatus.PENDING.value
        assert status_body["reviewed_at"] is None
        assert status_body["review_note"] == ""
        assert status_body["moderation_category"] == ""
        assert status_body["license_spdx"] == "Apache-2.0"
        assert "Apache-2.0" in status_body["license_notice"]
        assert len(status_body["data_licenses"]) == 1
        assert status_body["data_licenses"][0]["spdx"] == "CC-BY-4.0"
        assert status_body["answer_exposure"] == EnvHubAnswerExposure.WITHHELD.value
        assert len(status_body["static_checks"]) == 10
        assert len(status_body["certification_checks"]) == 8

        # Non-maintainer from another org still gets exact 404 as missing (Flow B9)
        other_status = other_client.get(_submission_url(ver_approve.id))
        missing_status = other_client.get(_submission_url(uuid.uuid4()))
        assert other_status.status_code == status.HTTP_404_NOT_FOUND
        assert other_status.json() == missing_status.json()

        # Maintainer cannot view another org's PRIVATE submission -> 404
        assert (
            maint_client.get(_submission_url(ver_private.id)).status_code
            == status.HTTP_404_NOT_FOUND
        )

        # Auth refusals on POST review/: anon 401, non-maintainer 403, org key 403, Hub token 403
        assert (
            anon_client.post(
                _review_url(ver_approve.id),
                {"decision": EnvHubReviewDecision.APPROVE.value},
                format="json",
            ).status_code
            == status.HTTP_401_UNAUTHORIZED
        )
        assert (
            non_maint_client.post(
                _review_url(ver_approve.id),
                {"decision": EnvHubReviewDecision.APPROVE.value},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        org_key_client = _create_org_api_key_client(
            maint_org, maint_ws, user=maint_user, key_type="user"
        )
        assert (
            org_key_client.post(
                _review_url(ver_approve.id),
                {"decision": EnvHubReviewDecision.APPROVE.value},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        maint_token_client = _hub_token_client(maint_user, maint_pub)
        assert (
            maint_token_client.post(
                _review_url(ver_approve.id),
                {"decision": EnvHubReviewDecision.APPROVE.value},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Maintainer session bound to a different org (SAML org scope) -> 403
        with patch("simulate.views.env_hub.scoped_org_id", return_value=other_org.id):
            assert (
                maint_client.post(
                    _review_url(ver_approve.id),
                    {"decision": EnvHubReviewDecision.APPROVE.value},
                    format="json",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )

        # Uncertified submission -> 409; private submission -> 404
        uncert_resp = maint_client.post(
            _review_url(ver_uncertified.id),
            {"decision": EnvHubReviewDecision.APPROVE.value},
            format="json",
        )
        assert uncert_resp.status_code == status.HTTP_409_CONFLICT
        assert uncert_resp.json()["code"] == PublishErrorCode.REVIEW_NOT_ELIGIBLE.value
        assert (
            maint_client.post(
                _review_url(ver_private.id),
                {"decision": EnvHubReviewDecision.APPROVE.value},
                format="json",
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )

        # Before approval, neither pending submission is in public_versions or catalogue?source=community
        assert not public_versions().filter(id=ver_approve.id).exists()
        assert (
            other_client.get(CATALOGUE_URL, {"source": "community"}).data["results"]
            == []
        )

        # Approve with private review note canary -> publishes atomically + AuditEvent
        approve_canary = "PRIVATE_APPROVE_NOTE_CANARY_101"
        approve_resp = maint_client.post(
            _review_url(ver_approve.id),
            {
                "decision": EnvHubReviewDecision.APPROVE.value,
                "note": approve_canary,
            },
            format="json",
        )
        assert approve_resp.status_code == status.HTTP_200_OK, approve_resp.json()
        approve_body = approve_resp.json()
        assert EnvHubReviewResponseSerializer(data=approve_body).is_valid()
        assert approve_body["review_status"] == EnvHubReviewStatus.APPROVED.value
        assert approve_body["published_at"] is not None
        assert approve_body["reviewed_at"] is not None

        ver_approve.refresh_from_db()
        entry_approve.refresh_from_db()
        assert ver_approve.review_status == EnvHubReviewStatus.APPROVED.value
        assert ver_approve.reviewed_by_id == maint_user.id
        assert ver_approve.reviewed_at is not None
        assert ver_approve.review_note == approve_canary
        assert ver_approve.published_at is not None
        assert entry_approve.latest_version_id == ver_approve.id
        assert public_versions().filter(id=ver_approve.id).exists()

        approve_audit = AuditEvent.objects.filter(
            action=EnvHubAuditAction.SUBMISSION_APPROVED.value,
            target_type=EnvHubAuditTarget.VERSION.value,
            target_id=str(ver_approve.id),
        ).first()
        assert approve_audit is not None
        assert approve_audit.actor_id == maint_user.id
        assert approve_audit.publisher_id == author_pub.id

        # Visible on public API (without leaking private review_note!) & catalogue?source=community
        public_detail = anon_client.get(
            f"{PUBLIC_BASE_URL}reviewauthor/review-approve-env/"
        )
        assert public_detail.status_code == status.HTTP_200_OK
        assert approve_canary not in public_detail.content.decode("utf-8")

        cat_comm = other_client.get(CATALOGUE_URL, {"source": "community"})
        assert cat_comm.status_code == status.HTTP_200_OK
        assert [item["hub_ref"] for item in cat_comm.data["results"]] == [
            "@reviewauthor/review-approve-env"
        ]

        # Re-reviewing an already approved submission -> 409
        assert (
            maint_client.post(
                _review_url(ver_approve.id),
                {"decision": EnvHubReviewDecision.REJECT.value, "note": "Too late"},
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )

        # Reject requires non-empty note (blank/whitespace -> 400)
        for bad_note in ("", "   "):
            blank_resp = maint_client.post(
                _review_url(ver_reject.id),
                {"decision": EnvHubReviewDecision.REJECT.value, "note": bad_note},
                format="json",
            )
            assert blank_resp.status_code == status.HTTP_400_BAD_REQUEST

        # Reject with valid note -> rejected, unpublished, AuditEvent written
        reject_note = "Dataset attribution URL does not match declared licence."
        reject_resp = maint_client.post(
            _review_url(ver_reject.id),
            {"decision": EnvHubReviewDecision.REJECT.value, "note": reject_note},
            format="json",
        )
        assert reject_resp.status_code == status.HTTP_200_OK, reject_resp.json()
        reject_body = reject_resp.json()
        assert reject_body["review_status"] == EnvHubReviewStatus.REJECTED.value
        assert reject_body["published_at"] is None
        assert reject_body["review_note"] == reject_note

        ver_reject.refresh_from_db()
        entry_reject.refresh_from_db()
        assert ver_reject.review_status == EnvHubReviewStatus.REJECTED.value
        assert ver_reject.reviewed_by_id == maint_user.id
        assert ver_reject.reviewed_at is not None
        assert ver_reject.review_note == reject_note
        assert ver_reject.published_at is None
        assert entry_reject.latest_version_id is None
        assert not public_versions().filter(id=ver_reject.id).exists()
        assert (
            anon_client.get(
                f"{PUBLIC_BASE_URL}reviewauthor/review-reject-env/"
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert AuditEvent.objects.filter(
            action=EnvHubAuditAction.SUBMISSION_REJECTED.value,
            target_type=EnvHubAuditTarget.VERSION.value,
            target_id=str(ver_reject.id),
        ).exists()


# ---------------------------------------------------------------------------
# 3. Quarantine & Restore (Flow B15) — 410 public/pull/fork, reversible, no note leak
# ---------------------------------------------------------------------------


def test_quarantine_and_restore_lifecycle_and_no_private_note_leak(
    release_archive_store: dict[str, bytes],
    presign_spy: list[tuple[str, timedelta]],
) -> None:
    maint_org, maint_ws = _create_org_and_workspace("QuarMaint")
    author_org, author_ws = _create_org_and_workspace("QuarAuthor")
    caller_org, caller_ws = _create_org_and_workspace("QuarCaller")
    author_pub = _create_publisher(author_org, handle="quarauthor")
    maint_pub = _create_publisher(maint_org, handle="quarmaint")
    _create_publisher(caller_org, handle="quarcaller")

    with override_settings(
        ENV_HUB_PUBLIC_API=True,
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=True,
        OMEGA_HUB_MAINTAINER_ORG_ID=str(maint_org.id),
    ):
        maint_user, maint_client = _make_maintainer(maint_org, maint_ws)
        caller_client = _member_client(caller_org, caller_ws)
        anon_client = APIClient()

        env_rel, full_suite, pub_suite = _create_sealed_release_pair(
            organization=author_org,
            workspace=author_ws,
            name="quar_env",
            archive_store=release_archive_store,
        )
        entry, version = _create_community_version(
            author_pub,
            name="quar-env",
            environment_release=env_rel,
            suite_release=full_suite,
            public_suite_release=pub_suite,
            review_status=EnvHubReviewStatus.APPROVED.value,
            publish=True,
        )
        _, private_ver = _create_community_version(
            author_pub,
            name="quar-private",
            visibility=EnvHubVisibility.PRIVATE.value,
            owner_org=author_org,
            owner_workspace=author_ws,
            review_status=EnvHubReviewStatus.NONE.value,
            publish=True,
        )

        # Selector enforces maintainer role and public visibility
        regular_user = _make_workspace_user(
            caller_org,
            caller_ws,
            org_role=OrganizationRoles.ADMIN,
            org_level=Level.ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            prefix="quar-nonmaint",
        )
        assert (
            entry_for_maintainer_moderation("quarauthor", "quar-env", regular_user)
            is None
        )
        assert (
            entry_for_maintainer_moderation("quarauthor", "quar-private", maint_user)
            is None
        )
        assert (
            entry_for_maintainer_moderation("quarauthor", "quar-env", maint_user)
            == entry
        )

        # Non-maintainer, org API key, Hub token all get 403; invalid category gets 400
        assert (
            caller_client.post(
                _moderate_url("quarauthor", "quar-env"),
                {
                    "action": EnvHubModerationAction.QUARANTINE.value,
                    "category": "breaks Hub rules",
                    "note": "Attempting quarantine",
                },
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        maint_key_client = _create_org_api_key_client(
            maint_org, maint_ws, user=maint_user, key_type="user"
        )
        assert (
            maint_key_client.post(
                _moderate_url("quarauthor", "quar-env"),
                {
                    "action": EnvHubModerationAction.QUARANTINE.value,
                    "category": "breaks Hub rules",
                    "note": "API key attempt",
                },
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            _hub_token_client(maint_user, maint_pub)
            .post(
                _moderate_url("quarauthor", "quar-env"),
                {
                    "action": EnvHubModerationAction.QUARANTINE.value,
                    "category": "breaks Hub rules",
                    "note": "Token attempt",
                },
                format="json",
            )
            .status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            maint_client.post(
                _moderate_url("quarauthor", "quar-env"),
                {
                    "action": EnvHubModerationAction.QUARANTINE.value,
                    "category": "not a real category",
                    "note": "Bad category",
                },
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # Maintainer quarantines entry with canary private note
        private_note_canary = "SUPER_SECRET_QUARANTINE_CANARY_991"
        quar_resp = maint_client.post(
            _moderate_url("quarauthor", "quar-env"),
            {
                "action": EnvHubModerationAction.QUARANTINE.value,
                "category": "breaks Hub rules",
                "note": private_note_canary,
            },
            format="json",
        )
        assert quar_resp.status_code == status.HTTP_200_OK, quar_resp.json()
        quar_body = quar_resp.json()
        assert EnvHubModerationResponseSerializer(data=quar_body).is_valid()
        assert quar_body["status"] == EnvHubEntryStatus.QUARANTINED.value
        assert quar_body["category"] == "breaks Hub rules"
        assert private_note_canary not in json.dumps(quar_body)

        entry.refresh_from_db()
        assert entry.status == EnvHubEntryStatus.QUARANTINED.value
        assert public_moderation_category(entry) == "breaks Hub rules"
        assert not public_versions().filter(id=version.id).exists()
        assert AuditEvent.objects.filter(
            action=EnvHubAuditAction.ENTRY_QUARANTINED.value,
            target_type=EnvHubAuditTarget.ENTRY.value,
            target_id=str(entry.id),
        ).exists()

        # Public API (detail, tasks, replays) returns 410 with public category, zero writes, no note leak
        for url in (
            f"{PUBLIC_BASE_URL}quarauthor/quar-env/",
            f"{PUBLIC_BASE_URL}quarauthor/quar-env/tasks/",
            f"{PUBLIC_BASE_URL}quarauthor/quar-env/replays/",
        ):
            with _assert_no_sql_writes():
                pub_resp = anon_client.get(url)
            assert pub_resp.status_code == status.HTTP_410_GONE, url
            pub_payload = pub_resp.json()
            assert EnvHubPublicNoticeGoneResponseSerializer(data=pub_payload).is_valid()
            validate_catalog_entry(pub_payload["notice"])
            assert pub_payload["status"] == EnvHubEntryStatus.QUARANTINED.value
            assert pub_payload["category"] == "breaks Hub rules"
            assert private_note_canary not in pub_resp.content.decode("utf-8")

        # Absent from public list and catalogue?source=community
        assert anon_client.get(PUBLIC_BASE_URL).json()["total"] == 0
        assert (
            caller_client.get(CATALOGUE_URL, {"source": "community"}).data["results"]
            == []
        )

        # Pull and fork return 410 with public category and NEVER private note
        pull_410 = caller_client.post(
            _pull_url("quarauthor", "quar-env"), {}, format="json"
        )
        fork_410 = caller_client.post(
            _fork_url("quarauthor", "quar-env"),
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY="quar-fork-1",
        )
        for gone_resp in (pull_410, fork_410):
            assert gone_resp.status_code == status.HTTP_410_GONE
            assert gone_resp.json()["status"] == EnvHubEntryStatus.QUARANTINED.value
            assert gone_resp.json()["category"] == "breaks Hub rules"
            assert private_note_canary not in gone_resp.content.decode("utf-8")

        # Status page shows public moderation_category
        sub_status = maint_client.get(_submission_url(version.id))
        assert sub_status.status_code == status.HTTP_200_OK
        assert sub_status.json()["moderation_category"] == "breaks Hub rules"

        # Re-quarantining already quarantined entry -> 409
        assert (
            maint_client.post(
                _moderate_url("quarauthor", "quar-env"),
                {
                    "action": EnvHubModerationAction.QUARANTINE.value,
                    "category": "breaks Hub rules",
                    "note": "Again",
                },
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )

        # Suspended publisher blocks restore (409)
        author_pub.suspended_at = timezone.now()
        author_pub.save(update_fields=["suspended_at", "updated_at"])
        assert (
            maint_client.post(
                _moderate_url("quarauthor", "quar-env"),
                {"action": EnvHubModerationAction.RESTORE.value, "note": "Try restore"},
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )
        author_pub.suspended_at = None
        author_pub.save(update_fields=["suspended_at", "updated_at"])

        # Maintainer restores quarantined entry -> back to LISTED, 200 public API, AuditEvent
        restore_resp = maint_client.post(
            _moderate_url("quarauthor", "quar-env"),
            {"action": EnvHubModerationAction.RESTORE.value, "note": "Issue resolved"},
            format="json",
        )
        assert restore_resp.status_code == status.HTTP_200_OK, restore_resp.json()
        assert restore_resp.json()["status"] == EnvHubEntryStatus.LISTED.value

        entry.refresh_from_db()
        assert entry.status == EnvHubEntryStatus.LISTED.value
        assert public_versions().filter(id=version.id).exists()
        assert (
            anon_client.get(f"{PUBLIC_BASE_URL}quarauthor/quar-env/").status_code
            == status.HTTP_200_OK
        )
        assert [
            item["hub_ref"]
            for item in caller_client.get(CATALOGUE_URL, {"source": "community"}).data[
                "results"
            ]
        ] == ["@quarauthor/quar-env"]
        assert AuditEvent.objects.filter(
            action=EnvHubAuditAction.ENTRY_RESTORED.value,
            target_type=EnvHubAuditTarget.ENTRY.value,
            target_id=str(entry.id),
        ).exists()

        # Restoring an already listed entry -> 409
        already_listed = maint_client.post(
            _moderate_url("quarauthor", "quar-env"),
            {"action": EnvHubModerationAction.RESTORE.value},
            format="json",
        )
        assert already_listed.status_code == status.HTTP_409_CONFLICT
        assert (
            already_listed.json()["code"] == PublishErrorCode.ENTRY_ALREADY_LISTED.value
        )


# ---------------------------------------------------------------------------
# 4. Flow B13 (API lane): Remove -> 410, blocklist.add_bare for all 4 digests, re-upload refused
# ---------------------------------------------------------------------------


def test_flow_b13_remove_blocks_all_digests_returns_410_and_refuses_reupload(
    release_archive_store: dict[str, bytes],
) -> None:
    maint_org, maint_ws = _create_org_and_workspace("RemMaint")
    author_org, author_ws = _create_org_and_workspace("RemAuthor")
    caller_org, caller_ws = _create_org_and_workspace("RemCaller")
    _create_publisher(author_org, handle="remauthor")
    _create_publisher(caller_org, handle="remcaller")

    with override_settings(
        ENV_HUB_PUBLIC_API=True,
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=True,
        OMEGA_HUB_MAINTAINER_ORG_ID=str(maint_org.id),
    ):
        maint_user, maint_client = _make_maintainer(maint_org, maint_ws)
        author_client = _admin_client(author_org, author_ws)
        caller_client = _member_client(caller_org, caller_ws)
        anon_client = APIClient()

        # 1. Submit a real public community package archive via POST /simulate/api/hub/submissions/
        package_files = _python_wheel_files(
            handle="remauthor",
            name="takedown-world",
            version="1.0.0",
        )
        archive_bytes = _pack_with_lock(package_files)
        submit_resp = author_client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive_bytes, "takedown-world.tar.gz"),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        assert submit_resp.status_code == status.HTTP_202_ACCEPTED, submit_resp.json()
        version_id = submit_resp.json()["id"]

        # Simulate certification completion with sealed env, full suite, and public train suite
        env_rel, full_suite, pub_suite = _create_sealed_release_pair(
            organization=author_org,
            workspace=author_ws,
            name="takedown_world",
            archive_store=release_archive_store,
        )
        assert pub_suite is not None
        version = EnvHubVersion.no_workspace_objects.select_related("entry").get(
            id=version_id
        )
        version.certification_status = EnvHubCertification.CERTIFIED.value
        version.certified_at = timezone.now()
        version.environment_release = env_rel
        version.suite_release = full_suite
        version.public_suite_release = pub_suite
        version.environment_digest = env_rel.digest
        version.suite_digest = full_suite.digest
        version.save(
            update_fields=[
                "certification_status",
                "certified_at",
                "environment_release",
                "suite_release",
                "public_suite_release",
                "environment_digest",
                "suite_digest",
                "updated_at",
            ]
        )

        # Approve submission so it becomes live
        approve_resp = maint_client.post(
            _review_url(version.id),
            {"decision": EnvHubReviewDecision.APPROVE.value},
            format="json",
        )
        assert approve_resp.status_code == status.HTTP_200_OK
        assert (
            anon_client.get(f"{PUBLIC_BASE_URL}remauthor/takedown-world/").status_code
            == status.HTTP_200_OK
        )

        # Remove requires category AND non-empty note -> 400 if note missing
        assert (
            maint_client.post(
                _moderate_url("remauthor", "takedown-world"),
                {
                    "action": EnvHubModerationAction.REMOVE.value,
                    "category": "security issue",
                    "note": "   ",
                },
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # 2. Maintainer removes entry with canary private note
        remove_canary = "PRIVATE_TAKEDOWN_CANARY_773"
        remove_resp = maint_client.post(
            _moderate_url("remauthor", "takedown-world"),
            {
                "action": EnvHubModerationAction.REMOVE.value,
                "category": "security issue",
                "note": remove_canary,
            },
            format="json",
        )
        assert remove_resp.status_code == status.HTTP_200_OK, remove_resp.json()
        remove_body = remove_resp.json()
        assert EnvHubModerationResponseSerializer(data=remove_body).is_valid()
        assert remove_body["status"] == EnvHubEntryStatus.REMOVED.value
        assert remove_body["category"] == "security issue"
        assert remove_canary not in json.dumps(remove_body)

        version.refresh_from_db()
        entry = version.entry
        entry.refresh_from_db()
        assert entry.status == EnvHubEntryStatus.REMOVED.value

        # 3. Verify blocklist.add_bare created BlockedDigest rows for package, archive, and release digests
        archive_hex = version.archive_sha256.removeprefix("sha256:")
        assert blocklist.is_blocked(digest=version.package_digest) is True
        assert blocklist.is_blocked(bundle_sha256=archive_hex) is True
        assert blocklist.is_blocked(digest=env_rel.digest) is True
        assert blocklist.is_blocked(digest=full_suite.digest) is True
        assert blocklist.is_blocked(digest=pub_suite.digest) is True

        assert BlockedDigest.objects.filter(
            digest=version.package_digest, lifted_at__isnull=True
        ).exists()
        assert BlockedDigest.objects.filter(
            bundle_sha256=archive_hex, lifted_at__isnull=True
        ).exists()
        assert BlockedDigest.objects.filter(
            digest=env_rel.digest, lifted_at__isnull=True
        ).exists()
        assert BlockedDigest.objects.filter(
            digest=full_suite.digest, lifted_at__isnull=True
        ).exists()
        assert BlockedDigest.objects.filter(
            digest=pub_suite.digest, lifted_at__isnull=True
        ).exists()

        # Verify AuditEvent written
        remove_audit = AuditEvent.objects.filter(
            action=EnvHubAuditAction.ENTRY_REMOVED.value,
            target_type=EnvHubAuditTarget.ENTRY.value,
            target_id=str(entry.id),
        ).first()
        assert remove_audit is not None
        assert remove_audit.actor_id == maint_user.id
        assert remove_audit.data["category"] == "security issue"
        assert remove_canary not in json.dumps(remove_audit.data)

        # 4. Public API returns 410 with public category and NEVER private note (zero writes)
        for url in (
            f"{PUBLIC_BASE_URL}remauthor/takedown-world/",
            f"{PUBLIC_BASE_URL}remauthor/takedown-world/tasks/",
            f"{PUBLIC_BASE_URL}remauthor/takedown-world/replays/",
        ):
            with _assert_no_sql_writes():
                gone = anon_client.get(url)
            assert gone.status_code == status.HTTP_410_GONE, url
            assert gone.json()["status"] == EnvHubEntryStatus.REMOVED.value
            assert gone.json()["category"] == "security issue"
            assert remove_canary not in gone.content.decode("utf-8")

        # Pull and fork return 410 and NEVER private note
        for resp in (
            caller_client.post(
                _pull_url("remauthor", "takedown-world"), {}, format="json"
            ),
            caller_client.post(
                _fork_url("remauthor", "takedown-world"),
                {},
                format="json",
                HTTP_IDEMPOTENCY_KEY="rem-fork-1",
            ),
        ):
            assert resp.status_code == status.HTTP_410_GONE
            assert resp.json()["status"] == EnvHubEntryStatus.REMOVED.value
            assert resp.json()["category"] == "security issue"
            assert remove_canary not in resp.content.decode("utf-8")

        # 5. Re-upload of the exact same bytes is refused (S10 package_blocked -> 422)
        reupload_resp = author_client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive_bytes, "takedown-world.tar.gz"),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        assert reupload_resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert reupload_resp.json()["code"] == PackageErrorCode.PACKAGE_BLOCKED.value
        assert remove_canary not in reupload_resp.content.decode("utf-8")

        # Also refused for private re-upload of the exact same bytes
        private_reupload = author_client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive_bytes, "takedown-world.tar.gz"),
                "visibility": EnvHubVisibility.PRIVATE.value,
            },
            format="multipart",
        )
        assert private_reupload.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert private_reupload.json()["code"] == PackageErrorCode.PACKAGE_BLOCKED.value

        # 6. Restore, quarantine, and repeat remove on removed entry all return 409
        assert (
            maint_client.post(
                _moderate_url("remauthor", "takedown-world"),
                {"action": EnvHubModerationAction.RESTORE.value, "note": "Undo"},
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )
        assert (
            maint_client.post(
                _moderate_url("remauthor", "takedown-world"),
                {
                    "action": EnvHubModerationAction.QUARANTINE.value,
                    "category": "security issue",
                    "note": "Quarantine removed",
                },
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )
        assert (
            maint_client.post(
                _moderate_url("remauthor", "takedown-world"),
                {
                    "action": EnvHubModerationAction.REMOVE.value,
                    "category": "security issue",
                    "note": "Remove again",
                },
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )


# ---------------------------------------------------------------------------
# 5. Report (Flow B15): signed-in user (incl. viewer), public-only selector, throttle 429
# ---------------------------------------------------------------------------


def test_report_public_only_auth_viewer_allowed_throttle_and_no_note_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    author_org, author_ws = _create_org_and_workspace("RepAuthor")
    reporter_org, reporter_ws = _create_org_and_workspace("RepUser")
    author_pub = _create_publisher(author_org, handle="repauthor")
    reporter_pub = _create_publisher(reporter_org, handle="reppub")

    with override_settings(
        ENV_HUB_PUBLIC_API=True,
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=True,
    ):
        pub_entry, _ = _create_community_version(
            author_pub,
            name="rep-public",
            review_status=EnvHubReviewStatus.APPROVED.value,
            publish=True,
        )
        _create_community_version(
            author_pub,
            name="rep-unpublished",
            review_status=EnvHubReviewStatus.PENDING.value,
            publish=False,
        )
        _create_community_version(
            author_pub,
            name="rep-private-other",
            visibility=EnvHubVisibility.PRIVATE.value,
            owner_org=author_org,
            owner_workspace=author_ws,
            review_status=EnvHubReviewStatus.NONE.value,
            publish=True,
        )
        _create_community_version(
            reporter_pub,
            name="rep-private-own",
            visibility=EnvHubVisibility.PRIVATE.value,
            owner_org=reporter_org,
            owner_workspace=reporter_ws,
            review_status=EnvHubReviewStatus.NONE.value,
            publish=True,
        )

        # Selector strictly sees ONLY public listed published entries
        assert public_entry_for_report("repauthor", "rep-public") == pub_entry
        assert public_entry_for_report("repauthor", "rep-unpublished") is None
        assert public_entry_for_report("repauthor", "rep-private-other") is None
        assert public_entry_for_report("reppub", "rep-private-own") is None

        anon_client = APIClient()
        member_client = _member_client(reporter_org, reporter_ws)
        viewer_client = _viewer_client(reporter_org, reporter_ws)
        admin_user = _make_workspace_user(
            reporter_org,
            reporter_ws,
            org_role=OrganizationRoles.ADMIN,
            org_level=Level.ADMIN,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            prefix="rep-admin",
        )
        org_key_client = _create_org_api_key_client(
            reporter_org, reporter_ws, user=admin_user, key_type="user"
        )
        token_client = _hub_token_client(admin_user, reporter_pub)

        report_payload = {
            "action": EnvHubModerationAction.REPORT.value,
            "category": "licence issue",
            "note": "PRIVATE_REPORT_CANARY_442",
        }

        # Anonymous -> 401; org API key -> 403; Hub token -> 403
        assert (
            anon_client.post(
                _moderate_url("repauthor", "rep-public"),
                report_payload,
                format="json",
            ).status_code
            == status.HTTP_401_UNAUTHORIZED
        )
        assert (
            org_key_client.post(
                _moderate_url("repauthor", "rep-public"),
                report_payload,
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            token_client.post(
                _moderate_url("repauthor", "rep-public"),
                report_payload,
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Private entries (both caller's own and another org's) and unpublished return 404
        for handle, name in (
            ("reppub", "rep-private-own"),
            ("repauthor", "rep-private-other"),
            ("repauthor", "rep-unpublished"),
        ):
            resp = member_client.post(
                _moderate_url(handle, name),
                report_payload,
                format="json",
            )
            assert resp.status_code == status.HTTP_404_NOT_FOUND, (handle, name)

        # Signed-in member AND workspace viewer can report public entry -> 200, stays LISTED, AuditEvent
        member_resp = member_client.post(
            _moderate_url("repauthor", "rep-public"),
            report_payload,
            format="json",
        )
        assert member_resp.status_code == status.HTTP_200_OK, member_resp.json()
        assert member_resp.json()["action"] == EnvHubModerationAction.REPORT.value
        assert member_resp.json()["status"] == EnvHubEntryStatus.LISTED.value
        assert member_resp.json()["category"] == "licence issue"
        assert "PRIVATE_REPORT_CANARY_442" not in member_resp.content.decode("utf-8")

        viewer_resp = viewer_client.post(
            _moderate_url("repauthor", "rep-public"),
            {
                "action": EnvHubModerationAction.REPORT.value,
                "category": "breaks Hub rules",
                "note": "Viewer report canary",
            },
            format="json",
        )
        assert viewer_resp.status_code == status.HTTP_200_OK, viewer_resp.json()

        # Viewer is STILL denied on yank/unlist
        assert (
            viewer_client.post(
                _moderate_url("reppub", "rep-private-own"),
                {"action": EnvHubModerationAction.UNLIST.value},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        pub_entry.refresh_from_db()
        assert pub_entry.status == EnvHubEntryStatus.LISTED.value
        assert (
            AuditEvent.objects.filter(
                action=EnvHubAuditAction.ENTRY_REPORTED.value,
                target_type=EnvHubAuditTarget.ENTRY.value,
                target_id=str(pub_entry.id),
            ).count()
            == 2
        )

        # Private report note never leaks on public API
        public_resp = anon_client.get(f"{PUBLIC_BASE_URL}repauthor/rep-public/")
        assert public_resp.status_code == status.HTTP_200_OK
        assert "PRIVATE_REPORT_CANARY_442" not in public_resp.content.decode("utf-8")

        # HubReportWriteThrottle enforces 429 when exceeded
        cache.clear()
        monkeypatch.setattr(HubReportWriteThrottle, "rate", "2/day")
        assert (
            member_client.post(
                _moderate_url("repauthor", "rep-public"),
                report_payload,
                format="json",
            ).status_code
            == status.HTTP_200_OK
        )
        assert (
            member_client.post(
                _moderate_url("repauthor", "rep-public"),
                report_payload,
                format="json",
            ).status_code
            == status.HTTP_200_OK
        )
        throttled = member_client.post(
            _moderate_url("repauthor", "rep-public"),
            report_payload,
            format="json",
        )
        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS


# ---------------------------------------------------------------------------
# 6. Catalogue ?source=community filtering, capabilities, and flag state
# ---------------------------------------------------------------------------


def test_catalogue_source_community_filters_by_review_and_moderation_state() -> None:
    maint_org, maint_ws = _create_org_and_workspace("CatCommMaint")
    author_org, _ = _create_org_and_workspace("CatCommAuthor")
    viewer_org, viewer_ws = _create_org_and_workspace("CatCommViewer")
    author_pub = _create_publisher(author_org, handle="catcommauthor")

    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=True,
        OMEGA_HUB_MAINTAINER_ORG_ID=str(maint_org.id),
    ):
        _, maint_client = _make_maintainer(maint_org, maint_ws)
        member_client = _member_client(viewer_org, viewer_ws)

        _create_community_version(
            author_pub,
            name="comm-approved",
            review_status=EnvHubReviewStatus.APPROVED.value,
            publish=True,
            title="Approved Community Env",
        )
        _create_community_version(
            author_pub,
            name="comm-pending",
            review_status=EnvHubReviewStatus.PENDING.value,
            publish=False,
            title="Pending Community Env",
        )
        _create_community_version(
            author_pub,
            name="comm-rejected",
            review_status=EnvHubReviewStatus.REJECTED.value,
            publish=False,
            title="Rejected Community Env",
        )
        _create_community_version(
            author_pub,
            name="comm-quarantined",
            status_value=EnvHubEntryStatus.QUARANTINED.value,
            review_status=EnvHubReviewStatus.APPROVED.value,
            publish=False,
            title="Quarantined Community Env",
        )
        _create_community_version(
            author_pub,
            name="comm-removed",
            status_value=EnvHubEntryStatus.REMOVED.value,
            review_status=EnvHubReviewStatus.APPROVED.value,
            publish=False,
            title="Removed Community Env",
        )

        # Regular member sees ONLY approved listed community entry with can_report=True, can_moderate=False
        member_resp = member_client.get(CATALOGUE_URL, {"source": "community"})
        assert member_resp.status_code == status.HTTP_200_OK, member_resp.data
        assert HarnessCatalogueListResponseSerializer(data=member_resp.data).is_valid()
        assert member_resp.data["features"] == {
            "private_registry": True,
            "community_hub": True,
            "benchmark_import": True,
        }
        assert [item["hub_ref"] for item in member_resp.data["results"]] == [
            "@catcommauthor/comm-approved"
        ]
        member_item = member_resp.data["results"][0]
        assert member_item["can_report"] is True
        assert member_item["can_moderate"] is False

        # Maintainer sees the same entry with can_report=True AND can_moderate=True
        maint_resp = maint_client.get(CATALOGUE_URL, {"source": "community"})
        assert maint_resp.status_code == status.HTTP_200_OK, maint_resp.data
        assert [item["hub_ref"] for item in maint_resp.data["results"]] == [
            "@catcommauthor/comm-approved"
        ]
        maint_item = maint_resp.data["results"][0]
        assert maint_item["can_report"] is True
        assert maint_item["can_moderate"] is True


def test_catalogue_hides_community_entries_facet_and_interest_when_public_publish_flag_off(
    release_archive_store: dict[str, bytes],
) -> None:
    author_org, author_ws = _create_org_and_workspace("CatRollbackAuthor")
    viewer_org, viewer_ws = _create_org_and_workspace("CatRollbackViewer")
    author_pub = _create_publisher(author_org, handle="rollbackauthor")
    viewer_pub = _create_publisher(viewer_org, handle="rollbackviewer")

    comm_env, comm_suite, comm_pub_suite = _create_sealed_release_pair(
        organization=author_org,
        workspace=author_ws,
        name="rollback_comm_world",
        archive_store=release_archive_store,
    )
    _create_community_version(
        author_pub,
        name="rollback-comm-world",
        environment_release=comm_env,
        suite_release=comm_suite,
        public_suite_release=comm_pub_suite,
        review_status=EnvHubReviewStatus.APPROVED.value,
        publish=True,
        title="Approved Rollback Community Env",
    )
    _create_community_version(
        viewer_pub,
        name="viewer-private-world",
        visibility=EnvHubVisibility.PRIVATE.value,
        owner_org=viewer_org,
        owner_workspace=viewer_ws,
        review_status=EnvHubReviewStatus.NONE.value,
        publish=True,
        title="Viewer Private Env",
    )

    viewer_client = _member_client(viewer_org, viewer_ws)
    author_client = _member_client(author_org, author_ws)
    community_entry_key = "hub:rollbackauthor/rollback-comm-world"
    private_entry_key = "hub:rollbackviewer/viewer-private-world"

    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=False,
    ):
        viewer_all = viewer_client.get(CATALOGUE_URL)
        assert viewer_all.status_code == status.HTTP_200_OK, viewer_all.data
        assert HarnessCatalogueListResponseSerializer(data=viewer_all.data).is_valid()
        assert viewer_all.data["features"] == {
            "private_registry": True,
            "community_hub": False,
            "benchmark_import": True,
        }
        assert [
            item["hub_ref"]
            for item in viewer_all.data["results"]
            if item["hub_ref"] is not None
        ] == ["@rollbackviewer/viewer-private-world"]
        assert all(
            item["source_kind"] != CatalogueSourceKind.COMMUNITY.value
            for item in viewer_all.data["results"]
        )
        viewer_source_facets = [
            option["value"] for option in viewer_all.data["facets"]["source"]
        ]
        assert CatalogueSourceKind.COMMUNITY.value not in viewer_source_facets
        assert CatalogueSourceKind.ORGANIZATION.value in viewer_source_facets

        viewer_comm = viewer_client.get(
            CATALOGUE_URL, {"source": CatalogueSourceKind.COMMUNITY.value}
        )
        assert viewer_comm.status_code == status.HTTP_200_OK, viewer_comm.data
        assert viewer_comm.data["results"] == []
        assert viewer_comm.data["filtered_total"] == 0
        assert all(
            option["value"] != CatalogueSourceKind.COMMUNITY.value
            for option in viewer_comm.data["facets"]["source"]
        )

        # Author org still sees its own workspace release, never tagged as source=community
        author_all = author_client.get(CATALOGUE_URL)
        assert author_all.status_code == status.HTTP_200_OK, author_all.data
        assert author_all.data["features"] == {
            "private_registry": True,
            "community_hub": False,
            "benchmark_import": True,
        }
        assert all(
            item["source_kind"] != CatalogueSourceKind.COMMUNITY.value
            for item in author_all.data["results"]
        )
        assert all(
            not item["can_moderate"] and not item["can_report"]
            for item in author_all.data["results"]
        )
        assert all(
            option["value"] != CatalogueSourceKind.COMMUNITY.value
            for option in author_all.data["facets"]["source"]
        )
        author_comm = author_client.get(
            CATALOGUE_URL, {"source": CatalogueSourceKind.COMMUNITY.value}
        )
        assert author_comm.status_code == status.HTTP_200_OK
        assert author_comm.data["results"] == []

        # Community hub interest is rejected (404), while private org hub interest still succeeds
        comm_interest_resp = viewer_client.post(
            CATALOGUE_INTEREST_URL,
            {"entry_key": community_entry_key},
            format="json",
        )
        assert comm_interest_resp.status_code == status.HTTP_404_NOT_FOUND

        author_comm_interest_resp = author_client.post(
            CATALOGUE_INTEREST_URL,
            {"entry_key": community_entry_key},
            format="json",
        )
        assert author_comm_interest_resp.status_code == status.HTTP_404_NOT_FOUND

        private_interest_resp = viewer_client.post(
            CATALOGUE_INTEREST_URL,
            {"entry_key": private_entry_key},
            format="json",
        )
        assert private_interest_resp.status_code == status.HTTP_200_OK
        assert private_interest_resp.data["entry_key"] == private_entry_key

    # Defensive facet check: _build_facets excludes community even if an entry has source_kind=community
    synthetic_entry = {
        "agent_type": "chat",
        "task_type": None,
        "category": "logistics",
        "support_status": "checks_pending",
        "splits": ["train"],
        "source_kind": CatalogueSourceKind.COMMUNITY.value,
        "release_status": "locked",
    }
    hidden_facets = _build_facets([synthetic_entry], include_community_source=False)
    assert hidden_facets["source"] == []
    shown_facets = _build_facets([synthetic_entry], include_community_source=True)
    assert [option["value"] for option in shown_facets["source"]] == [
        CatalogueSourceKind.COMMUNITY.value
    ]

    # Enabling both R2 and R3 restores community listing, facet, and interest
    with override_settings(
        ENV_HUB_PRIVATE_PUBLISH=True,
        ENV_HUB_PUBLIC_PUBLISH=True,
    ):
        enabled_comm = viewer_client.get(
            CATALOGUE_URL, {"source": CatalogueSourceKind.COMMUNITY.value}
        )
        assert enabled_comm.status_code == status.HTTP_200_OK, enabled_comm.data
        assert enabled_comm.data["features"] == {
            "private_registry": True,
            "community_hub": True,
            "benchmark_import": True,
        }
        assert [item["hub_ref"] for item in enabled_comm.data["results"]] == [
            "@rollbackauthor/rollback-comm-world"
        ]
        assert CatalogueSourceKind.COMMUNITY.value in [
            option["value"] for option in enabled_comm.data["facets"]["source"]
        ]
        enabled_interest = viewer_client.post(
            CATALOGUE_INTEREST_URL,
            {"entry_key": community_entry_key},
            format="json",
        )
        assert enabled_interest.status_code == status.HTTP_200_OK
        assert enabled_interest.data["entry_key"] == community_entry_key
