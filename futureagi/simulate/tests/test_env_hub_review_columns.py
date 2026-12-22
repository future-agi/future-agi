"""Tests for EnvHubVersion review columns and migration 0205_env_hub_review."""

from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, migrations, models
from django.db.migrations.loader import MigrationLoader
from django.db.models import Q
from django.utils import timezone

from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubEntry,
    EnvHubReviewStatus,
    EnvHubVersion,
)

pytestmark = pytest.mark.django_db

ENVIRONMENT_DIGEST = "sha256:" + ("a" * 64)
SUITE_DIGEST = "sha256:" + ("b" * 64)


@pytest.fixture
def publisher(organization) -> Publisher:
    return Publisher.objects.create(
        handle="community-review-test",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name="Community Review Test",
        tier=Publisher.Tier.COMMUNITY,
    )


@pytest.fixture
def public_entry(publisher) -> EnvHubEntry:
    return EnvHubEntry.objects.create(
        publisher=publisher,
        name="review-env",
        visibility=EnvHubEntry.Visibility.PUBLIC,
        title="Reviewable Environment",
    )


def _version_kwargs(entry: EnvHubEntry, **overrides) -> dict:
    defaults = {
        "entry": entry,
        "version": "1.0.0",
        "semver_key": "000001.000000.000000",
        "packaging_kind": EnvHubVersion.Packaging.RELEASE_PAIR,
        "runtime_kind": "release_pair_world",
        "license_spdx": "Apache-2.0",
        "commercial_safe": True,
        "domain": "enterprise",
        "answer_exposure": EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM,
    }
    defaults.update(overrides)
    return defaults


def _column_metadata(table: str, column: str) -> tuple[str | None, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        row = cursor.fetchone()
    assert row is not None
    return row


def test_review_columns_choices_defaults_and_db_defaults(public_entry):
    assert EnvHubVersion.ReviewStatus is EnvHubReviewStatus
    assert EnvHubVersion.ReviewStatus.values == [
        "none",
        "pending",
        "approved",
        "rejected",
    ]

    review_status_field = EnvHubVersion._meta.get_field("review_status")
    reviewed_by_field = EnvHubVersion._meta.get_field("reviewed_by")
    reviewed_at_field = EnvHubVersion._meta.get_field("reviewed_at")
    review_note_field = EnvHubVersion._meta.get_field("review_note")

    assert review_status_field.max_length == 16
    assert review_status_field.null is False
    assert review_status_field.default == EnvHubVersion.ReviewStatus.NONE
    assert review_status_field.db_default == EnvHubVersion.ReviewStatus.NONE.value
    assert list(review_status_field.choices) == EnvHubVersion.ReviewStatus.choices

    assert reviewed_by_field.null is True
    assert reviewed_by_field.blank is True
    assert reviewed_by_field.remote_field.on_delete is models.SET_NULL
    assert reviewed_by_field.remote_field.related_name == "+"

    assert reviewed_at_field.null is True
    assert reviewed_at_field.blank is True

    assert review_note_field.null is False
    assert review_note_field.blank is True
    assert review_note_field.default == ""
    assert review_note_field.db_default == ""

    table_name = EnvHubVersion._meta.db_table
    status_default, status_nullable = _column_metadata(
        table_name, review_status_field.column
    )
    assert status_nullable == "NO"
    assert status_default is not None
    assert status_default.split("::")[0] == "'none'"

    note_default, note_nullable = _column_metadata(
        table_name, review_note_field.column
    )
    assert note_nullable == "NO"
    assert note_default is not None
    assert note_default.split("::")[0] == "''"

    _, reviewed_by_nullable = _column_metadata(table_name, reviewed_by_field.column)
    _, reviewed_at_nullable = _column_metadata(table_name, reviewed_at_field.column)
    assert reviewed_by_nullable == "YES"
    assert reviewed_at_nullable == "YES"

    version = EnvHubVersion.objects.create(**_version_kwargs(public_entry))
    version.refresh_from_db()
    assert version.review_status == EnvHubVersion.ReviewStatus.NONE
    assert version.reviewed_by is None
    assert version.reviewed_at is None
    assert version.review_note == ""


def test_legacy_raw_sql_insert_omitting_review_columns_succeeds(public_entry):
    legacy_version_id = uuid.uuid4()
    now = timezone.now()

    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO simulate_env_hub_version (
                id, created_at, updated_at, deleted, entry_id,
                version, semver_key, package_digest, archive_sha256,
                packaging_kind, runtime_kind, license_spdx, license_notice,
                data_licenses, commercial_safe, byo_only, domain,
                modalities, split_counts, certification_status, answer_exposure,
                withheld_globs, preview, environment_digest, suite_digest,
                object_key, yanked_reason
            ) VALUES (
                %s, %s, %s, false, %s,
                '1.0.0', '000001.000000.000000', '', '',
                'release_pair', 'release_pair_world', 'Apache-2.0', '',
                '[]'::jsonb, true, false, 'enterprise',
                '[]'::jsonb, '{}'::jsonb, 'none', 'public_upstream',
                '[]'::jsonb, '{}'::jsonb, '', '',
                '', ''
            )
            """,
            [str(legacy_version_id), now, now, str(public_entry.pk)],
        )

    inserted = EnvHubVersion._base_manager.get(pk=legacy_version_id)
    assert inserted.review_status == EnvHubVersion.ReviewStatus.NONE
    assert inserted.review_note == ""
    assert inserted.reviewed_by_id is None
    assert inserted.reviewed_at is None


def test_rejected_submission_differs_from_waiting_and_open_submissions_are_countable(
    public_entry, user
):
    now = timezone.now()

    queued_submission = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.0",
            semver_key="000001.000000.000000",
            certification_status=EnvHubVersion.Certification.PENDING,
            review_status=EnvHubVersion.ReviewStatus.NONE,
        )
    )
    certifying_submission = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.1",
            semver_key="000001.000000.000001",
            certification_status=EnvHubVersion.Certification.CERTIFYING,
            review_status=EnvHubVersion.ReviewStatus.NONE,
        )
    )
    waiting_review_submission = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.2",
            semver_key="000001.000000.000002",
            certification_status=EnvHubVersion.Certification.CERTIFIED,
            certified_at=now,
            environment_digest=ENVIRONMENT_DIGEST,
            suite_digest=SUITE_DIGEST,
            review_status=EnvHubVersion.ReviewStatus.PENDING,
        )
    )
    rejected_submission = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.3",
            semver_key="000001.000000.000003",
            certification_status=EnvHubVersion.Certification.CERTIFIED,
            certified_at=now,
            environment_digest=ENVIRONMENT_DIGEST,
            suite_digest=SUITE_DIGEST,
            review_status=EnvHubVersion.ReviewStatus.REJECTED,
            reviewed_by=user,
            reviewed_at=now,
            review_note="Missing dataset license notice.",
        )
    )
    approved_submission = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.4",
            semver_key="000001.000000.000004",
            certification_status=EnvHubVersion.Certification.CERTIFIED,
            certified_at=now,
            published_at=now,
            environment_digest=ENVIRONMENT_DIGEST,
            suite_digest=SUITE_DIGEST,
            review_status=EnvHubVersion.ReviewStatus.APPROVED,
            reviewed_by=user,
            reviewed_at=now,
        )
    )
    failed_certification = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.5",
            semver_key="000001.000000.000005",
            certification_status=EnvHubVersion.Certification.REJECTED,
            review_status=EnvHubVersion.ReviewStatus.NONE,
        )
    )

    assert rejected_submission.review_status != waiting_review_submission.review_status
    assert rejected_submission.review_status == EnvHubVersion.ReviewStatus.REJECTED
    assert waiting_review_submission.review_status == EnvHubVersion.ReviewStatus.PENDING
    assert rejected_submission.review_note == "Missing dataset license notice."
    assert rejected_submission.reviewed_by == user
    assert rejected_submission.reviewed_at == now

    publisher_versions = EnvHubVersion.objects.filter(
        entry__publisher=public_entry.publisher
    )
    open_submissions = publisher_versions.filter(
        Q(
            certification_status__in=(
                EnvHubVersion.Certification.PENDING,
                EnvHubVersion.Certification.CERTIFYING,
            )
        )
        | Q(review_status=EnvHubVersion.ReviewStatus.PENDING)
    )
    assert open_submissions.count() == 3
    assert set(open_submissions.values_list("pk", flat=True)) == {
        queued_submission.pk,
        certifying_submission.pk,
        waiting_review_submission.pk,
    }
    assert set(
        publisher_versions.filter(
            review_status=EnvHubVersion.ReviewStatus.REJECTED
        ).values_list("pk", flat=True)
    ) == {rejected_submission.pk}
    assert set(
        publisher_versions.filter(
            review_status=EnvHubVersion.ReviewStatus.APPROVED
        ).values_list("pk", flat=True)
    ) == {approved_submission.pk}
    assert failed_certification.pk not in set(
        open_submissions.values_list("pk", flat=True)
    )


def test_reviewed_by_sets_null_when_reviewer_user_deleted(public_entry, organization):
    user_model = get_user_model()
    reviewer = user_model.objects.create_user(
        email=f"hub-reviewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Hub Reviewer",
        organization=organization,
    )
    reviewed_at = timezone.now()
    version = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            review_status=EnvHubVersion.ReviewStatus.REJECTED,
            reviewed_by=reviewer,
            reviewed_at=reviewed_at,
            review_note="Held-out tasks exposed in preview.",
        )
    )

    user_model._base_manager.filter(pk=reviewer.pk).delete()

    version.refresh_from_db()
    assert version.reviewed_by is None
    assert version.reviewed_by_id is None
    assert version.review_status == EnvHubVersion.ReviewStatus.REJECTED
    assert version.reviewed_at == reviewed_at
    assert version.review_note == "Held-out tasks exposed in preview."


def test_review_migration_single_leaf_dependency_and_no_data_operations():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    assert loader.graph.leaf_nodes("simulate") == [
        ("simulate", "0205_env_hub_review")
    ]

    migration = loader.disk_migrations[("simulate", "0205_env_hub_review")]
    assert ("simulate", "0204_env_hub_evidence") in migration.dependencies
    assert not any(
        isinstance(operation, (migrations.RunPython, migrations.RunSQL))
        for operation in migration.operations
    )
