"""Regression tests for environments backend fixes: URL origin parsing, ready split board
and choose refusal, legacy workspace-less unlock admin check, source-review lock ordering,
image-world build claim ownership and list defer, pre-lock evidence archive reads, build
attribution log fingerprint redaction, and pre-publish quality review digests."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import serializers as drf_serializers
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessImageWorldInspection,
    HarnessLockedVersion,
    HarnessScenarioQualityReview,
    HarnessSourceReview,
    HostedHarnessJob,
    HostedHarnessScenario,
    QualityReviewStatus,
)
from simulate.selectors import harness_quality_review as quality_selectors
from simulate.services import harness_image_worlds, harness_quality_review
from simulate.services import harness_source_reviews as source_reviews
from simulate.services.evidence_import import add_to_suite
from simulate.services.harness_image_worlds import (
    REVIEW_SECTIONS,
    claim_image_world_build,
    list_inspections_for_scope,
    release_image_world_claim,
)
from simulate.services.harness_scenarios import index_scenarios
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.locked_versions import (
    choose_split,
    lock_version,
    split_board,
    unlock_version,
)
from simulate.services.harness_versioning.release_versions import land_release_pair
from simulate.services.harness_versioning.versions import default_pair
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _emit_attribution_side_effects
from simulate.services.url_gym import (
    _validate_extra_origin,
    _validate_https_public_url,
    validate_website_source,
)
from simulate.tests.test_evidence_drafts import _certifies
from simulate.tests.test_harness_compositions import _hosted, _sha
from simulate.tests.test_harness_locked_versions import (
    _environment as _lock_environment,
)
from simulate.tests.test_harness_locked_versions import (
    _scenarios as _lock_scenarios,
)
from simulate.tests.test_harness_locked_versions import (
    _suite as _lock_suite,
)
from simulate.tests.test_harness_quality_review import _add_active_suite_version
from simulate.tests.test_harness_ready_locks import _keys as _ready_keys
from simulate.tests.test_harness_ready_locks import _suite as _ready_suite
from simulate.tests.test_harness_ready_locks import _system_environment
from simulate.tests.test_harness_scenario_amend import SUITE as _AMEND_SUITE
from simulate.tests.test_harness_scenario_amend import _job as _amend_job
from simulate.tests.test_harness_versioning_backfill import _RealisticStorage
from simulate.tests.test_harness_versioning_rollback import _built
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.logging.credential_scrub import scrub_credentials_event
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


@pytest.fixture
def fake_storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


# ---------------------------------------------------------------------------
# Point 1: Malformed extra_origins / URL gives 400 ValidationError, not 500
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_origin",
    [
        "https://[::1",
        "[::1",
        "https://[::1:8080",
        "https://[::1]:bad",
        "https://example.com:999999",
    ],
)
def test_malformed_extra_origins_returns_validation_error_not_value_error(
    bad_origin: str,
) -> None:
    err = _validate_extra_origin(bad_origin)
    assert err is not None

    with (
        patch("simulate.services.url_gym.check_outbound_url"),
        patch("simulate.services.url_gym.assert_url_host_public"),
    ):
        with pytest.raises(drf_serializers.ValidationError) as exc_info:
            validate_website_source(
                {
                    "url": "https://shop.example.com",
                    "authorization_attested": True,
                    "extra_origins": [bad_origin],
                }
            )
    assert "extra_origins" in exc_info.value.detail


def test_malformed_https_url_returns_error_not_value_error() -> None:
    host, err = _validate_https_public_url("https://[::1")
    assert host is None
    assert err is not None


# ---------------------------------------------------------------------------
# Point 6: Ready-derived environment split board matches lock & choose -> 409
# ---------------------------------------------------------------------------


def test_ready_environment_split_board_matches_lock_and_choose_refuses_409(
    user, workspace, settings, monkeypatch
) -> None:
    from simulate.services import harness_releases as releases

    settings.HARNESS_VERSIONING_ENABLED = True
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(releases, "_download", stored.__getitem__)
    monkeypatch.setattr(releases, "_upload", stored.__setitem__)

    ready_env_release = _system_environment(
        digest=_sha("e"),
        name="retail",
        object_key="releases/ready-env",
        tools=[{"name": "get_order", "description": "", "parameters": {}}],
        manifest={"metadata": {"catalogue": {"title": "Retail returns"}}},
    )
    keys = _ready_keys(30)
    explicit_splits = {
        key: ("test" if i < 10 else "train") for i, key in enumerate(keys)
    }
    ready_suite_release = _ready_suite(
        stored,
        ready_env_release,
        keys,
        letter="a",
        organization=None,
        splits=explicit_splits,
    )
    environment = _hosted(
        user.organization, workspace, ready_suite_release, key="ready-board"
    )
    with transaction.atomic():
        land_release_pair(environment)
    environment.refresh_from_db()

    board = split_board(environment)
    assert board["locked_version"] is None
    by_key = {row["key"]: (row["split"], row["source"]) for row in board["tasks"]}
    assert {key: split for key, (split, _) in by_key.items()} == explicit_splits
    assert {source for _, source in by_key.values()} == {"fixed"}

    first_scenario = HostedHarnessScenario.no_workspace_objects.filter(
        job=environment
    ).first()
    assert first_scenario is not None
    with pytest.raises(HostedHarnessError) as exc_info:
        choose_split(environment, first_scenario.id, "test", user=user)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "ready_split_fixed"


# ---------------------------------------------------------------------------
# Point 7: Default workspace admin can unlock legacy workspace=None env
# ---------------------------------------------------------------------------


def test_default_workspace_admin_can_unlock_legacy_workspace_none_environment(
    user, workspace, settings, fake_storage
) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True
    workspace.is_default = True
    workspace.is_active = True
    workspace.save(update_fields=["is_default", "is_active"])

    environment = _lock_environment(user, workspace, fake_storage)
    _lock_suite(environment, _lock_scenarios(20))
    pair = default_pair(environment)
    assert pair is not None
    lock_version(
        environment,
        environment_version_id=pair.environment.id,
        suite_version_id=pair.suite.id,
        user=user,
    )
    # Simulate legacy environment created before workspace assignment.
    HostedHarnessJob.no_workspace_objects.filter(pk=environment.pk).update(
        workspace=None
    )
    environment.refresh_from_db()
    assert environment.workspace_id is None

    locked_version = HarnessLockedVersion.no_workspace_objects.get(
        environment=environment
    )

    def _make_member_user(
        *, target_workspace: Workspace, ws_role: str, ws_level: int
    ) -> User:
        member = User.objects.create_user(
            email=f"u-{uuid.uuid4().hex[:8]}@example.invalid",
            password="Synthetic-password-1",
            name="Member",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
            user=member,
            organization=user.organization,
            defaults={"role": OrganizationRoles.MEMBER, "level": Level.MEMBER},
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=target_workspace,
            role=ws_role,
            level=ws_level,
            organization_membership=org_membership,
            is_active=True,
        )
        return member

    other_ws = Workspace.no_workspace_objects.create(
        name="Non-default",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_ws_admin = _make_member_user(
        target_workspace=other_ws,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    default_ws_member = _make_member_user(
        target_workspace=workspace,
        ws_role=OrganizationRoles.MEMBER,
        ws_level=Level.MEMBER,
    )
    default_ws_admin = _make_member_user(
        target_workspace=workspace,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )

    # Non-default workspace admin and default-workspace regular member remain refused (403).
    for disallowed in (other_ws_admin, default_ws_member):
        with pytest.raises(HostedHarnessError) as exc_info:
            unlock_version(environment, locked_version.id, user=disallowed)
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "unlock_admin_only"

    # Default workspace admin unlocks the legacy workspace=None environment cleanly.
    unlock_version(environment, locked_version.id, user=default_ws_admin)
    locked_version.refresh_from_db()
    assert locked_version.unlocked_at is not None
    assert locked_version.unlocked_by_id == default_ws_admin.id


# ---------------------------------------------------------------------------
# Point 9: Source review _find(lock=True) and _record_acceptance lock job first with of=("self",)
# ---------------------------------------------------------------------------


def test_source_review_find_lock_and_record_acceptance_lock_owner_first_with_of_self(
    user, workspace
) -> None:
    owner = HostedHarnessJob.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        state=HostedHarnessJob.State.QUEUED,
        current_stage="awaiting_review",
        payload={
            "metadata": {
                "design": {"name": "Source lock test"},
                "source_review_basis": {
                    "revision": 1,
                    "schema_digest": source_reviews.schema_digest(
                        {"fields": [{"name": "id", "data_type": "string"}]}
                    ),
                    "destination_schema": {
                        "fields": [{"name": "id", "data_type": "string"}]
                    },
                },
            }
        },
    )
    review = HarnessSourceReview.objects.create(
        organization=user.organization,
        workspace=workspace,
        owner=owner,
        owner_kind=HarnessSourceReview.Owner.DESIGN,
        state=HarnessSourceReview.State.READY,
        basis={
            "revision": 1,
            "schema_digest": source_reviews.schema_digest(
                {"fields": [{"name": "id", "data_type": "string"}]}
            ),
        },
        staged_digest="a" * 64,
        draft_digest="b" * 64,
        preview={"sources": []},
        expires_at=timezone.now() + timedelta(hours=1),
    )
    job_table = HostedHarnessJob._meta.db_table
    review_table = HarnessSourceReview._meta.db_table
    scope = {
        "organization_id": user.organization_id,
        "workspace_id": workspace.id,
    }

    with CaptureQueriesContext(connection) as find_queries:
        with transaction.atomic():
            found = source_reviews._find(review.id, scope, lock=True)
            assert found.owner.pk == owner.pk

    find_locks = [
        q["sql"] for q in find_queries.captured_queries if "FOR UPDATE" in q["sql"]
    ]
    assert len(find_locks) >= 2
    assert f'FOR UPDATE OF "{job_table}"' in find_locks[0]
    assert f'FOR UPDATE OF "{review_table}"' in find_locks[1]

    # Exercise _record_acceptance lock ordering (owner locked before review, both OF self).
    with CaptureQueriesContext(connection) as accept_queries:
        source_reviews._record_acceptance(
            review.id, "non-matching-attempt", user, {}, ({}, "")
        )

    accept_locks = [
        q["sql"] for q in accept_queries.captured_queries if "FOR UPDATE" in q["sql"]
    ]
    assert len(accept_locks) >= 2
    assert f'FOR UPDATE OF "{job_table}"' in accept_locks[0]
    assert f'FOR UPDATE OF "{review_table}"' in accept_locks[1]


# ---------------------------------------------------------------------------
# Point 11 & 12b: Image World build claim ownership & list defer
# ---------------------------------------------------------------------------


def _make_reviewed_image_world(
    organization, workspace, user
) -> HarnessImageWorldInspection:
    return HarnessImageWorldInspection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        name="claim_guard_world",
        image_ref="ghcr.io/example/world@sha256:" + "1" * 64,
        runtime=HarnessImageWorldInspection.Runtime.SQLITE_MCP,
        probe_source="docker",
        resolved_image_digest="sha256:" + "1" * 64,
        status=HarnessImageWorldInspection.Status.INSPECTED,
        reviews=dict.fromkeys(REVIEW_SECTIONS, True),
        alk_inspection={
            "image_ref": "ghcr.io/example/world@sha256:" + "1" * 64,
            "resolved_image_digest": "sha256:" + "1" * 64,
            "runtime": "sqlite_mcp",
            "tables": [
                {"name": "orders", "columns": [{"name": "id", "type": "INTEGER"}]}
            ],
            "tools": [{"name": "get_order", "description": "Fetch order"}],
        },
        schema_sql="CREATE TABLE orders (id INTEGER PRIMARY KEY);" * 20,
    )


def test_concurrent_image_world_release_does_not_clear_another_requests_claim(
    organization, workspace, user, monkeypatch
) -> None:
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda *_args, **_kwargs: "fp-claim-guard",
    )
    row = _make_reviewed_image_world(organization, workspace, user)

    # Request A claims the inspection.
    build_a = claim_image_world_build(row)
    assert build_a.existing_job is None
    assert build_a.claim_updated_at is not None

    # Request B arrives concurrently before Request A binds its design_job.
    build_b = claim_image_world_build(row)
    assert build_b.existing_job is None
    assert build_b.claim_updated_at is None

    # Request B fails submission and attempts to release: Request A's claim must remain BUILDING.
    release_image_world_claim(row, claim_updated_at=build_b.claim_updated_at)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING

    # Request A releases its own claim -> cleanly reverts to INSPECTED.
    release_image_world_claim(row, claim_updated_at=build_a.claim_updated_at)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.INSPECTED

    # Request C claims -> stale delayed release from Request A must NOT clear Request C's claim.
    build_c = claim_image_world_build(row)
    assert build_c.claim_updated_at is not None
    assert build_c.claim_updated_at != build_a.claim_updated_at
    release_image_world_claim(row, claim_updated_at=build_a.claim_updated_at)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING


def test_image_world_list_defers_alk_inspection_and_schema_sql(
    organization, workspace, user
) -> None:
    from simulate.serializers.harness_image_world import (
        HarnessImageWorldResponseSerializer,
    )

    _make_reviewed_image_world(organization, workspace, user)
    table = HarnessImageWorldInspection._meta.db_table

    with CaptureQueriesContext(connection) as list_queries:
        rows = list_inspections_for_scope(organization, workspace)
        serialized = HarnessImageWorldResponseSerializer(rows, many=True).data

    assert len(rows) == 1
    assert len(serialized) == 1
    select_sql = next(
        q["sql"] for q in list_queries.captured_queries if f'FROM "{table}"' in q["sql"]
    )
    assert "alk_inspection" not in select_sql
    assert "schema_sql" not in select_sql
    # Serializing the list response must not trigger lazy queries for deferred columns.
    table_queries = [
        q["sql"] for q in list_queries.captured_queries if f'FROM "{table}"' in q["sql"]
    ]
    assert len(table_queries) == 1


# ---------------------------------------------------------------------------
# Point 13: Evidence import add_to_suite reads case archives BEFORE job lock
# ---------------------------------------------------------------------------


def test_evidence_add_to_suite_reads_case_archives_before_job_lock(
    user, workspace, settings, fake_storage, monkeypatch
) -> None:
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    environment = _built(user, workspace, "evidence-prelock")

    project = Project.objects.create(
        name="Pre-lock project",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    evidence_import = EvidenceImport.objects.create(
        organization=user.organization,
        workspace=workspace,
        environment=environment,
        project=project,
        source_kind=EvidenceImport.SourceKind.SESSION,
    )
    proposal_key = (
        f"harness-authoring/{user.organization_id}/{environment.id}/"
        f"proposals/{uuid.uuid4().hex}.tar.gz"
    )
    scenario_key = "imported_case_one"
    proposal_bytes = archives.pack_archive(
        {
            f"scenarios/{scenario_key}/scenario.json": json.dumps(
                {
                    "name": "Imported case one",
                    "scenario_key": scenario_key,
                    "instruction": "Help the caller.",
                    "tests": "Check refund.",
                    "sub_goals": [],
                }
            ).encode()
        }
    )
    archives.put_archive(proposal_key, proposal_bytes)

    case = EvidenceImportCase.objects.create(
        evidence_import=evidence_import,
        position=0,
        source_id=str(uuid.uuid4()),
        digest="d" * 64,
        status=EvidenceImportCase.Status.DRAFTED,
        scenario_key=scenario_key,
        proposal_object_key=proposal_key,
        environment_hash=environment.environment_version.hash,
        parts={},
    )

    events: list[str] = []
    job_table = HostedHarnessJob._meta.db_table
    orig_get_archive = archives.get_archive

    def tracked_get_archive(key: str) -> bytes:
        if key == proposal_key:
            events.append("read_case_archive")
        return orig_get_archive(key)

    def track_sql(execute, sql, params, many, context):
        if f'FROM "{job_table}"' in sql and "FOR UPDATE" in sql:
            events.append("lock_job")
        return execute(sql, params, many, context)

    monkeypatch.setattr(archives, "get_archive", tracked_get_archive)
    with _certifies(), connection.execute_wrapper(track_sql):
        add_to_suite(
            evidence_import,
            [str(case.id)],
            expected={},
            idempotency_key=f"prelock-{uuid.uuid4().hex}",
            user=user,
        )

    assert "read_case_archive" in events
    assert "lock_job" in events
    assert events.index("read_case_archive") < events.index("lock_job")
    # Every read of the case proposal archive happened before the first job lock.
    assert max(
        i for i, e in enumerate(events) if e == "read_case_archive"
    ) < events.index("lock_job")


# ---------------------------------------------------------------------------
# Point 15b: Failed build attribution log fingerprint survives credential scrub
# ---------------------------------------------------------------------------


def test_failed_build_attribution_log_fingerprint_survives_credential_scrub() -> None:
    attempt = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        incident_ref="INC-1234",
        terminal_failure={"message": "BundleAuthorError: unsupported Dockerfile"},
    )
    verdict = SimpleNamespace(
        attribution="user_code",
        code="authoring_runtime_validation_failed",
        evidence_source="terminal_failure",
        signature="BundleAuthorError:runtime_dockerfile_unsupported",
    )
    with capture_logs() as cap:
        _emit_attribution_side_effects(attempt, verdict, exit_code=1)

    attributed = next(e for e in cap if e.get("event") == "harness_build_attributed")
    scrubbed = scrub_credentials_event(None, "info", dict(attributed))
    assert (
        scrubbed.get("failure_fingerprint")
        == "BundleAuthorError:runtime_dockerfile_unsupported"
    )
    assert "signature" not in scrubbed
    assert "[hidden: credential-field]" not in json.dumps(scrubbed)


# ---------------------------------------------------------------------------
# Point 15d: Pre-publish quality review stores non-empty digest & tracks staleness
# ---------------------------------------------------------------------------


def test_pre_publish_quality_review_stores_non_empty_digest_and_tracks_staleness(
    user, workspace
) -> None:
    environment = _amend_job(user, workspace, _AMEND_SUITE)
    index_scenarios(environment, _AMEND_SUITE)
    keys = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment)
        .order_by("number")
        .values_list("scenario_key", flat=True)
    )
    first, second = keys[0], keys[1]

    # Single and bulk pre-publish quality reviews must persist a non-empty digest.
    single_out = harness_quality_review.set_quality_review(
        environment=environment,
        scenario_key=first,
        status=QualityReviewStatus.LOOKS_GOOD,
        note="Reviewed before publish",
        user=user,
    )
    assert single_out["quality_review"]["stale"] is False

    bulk_out = harness_quality_review.bulk_set_quality_review(
        environment=environment,
        scenario_keys=[second],
        status=QualityReviewStatus.FLAGGED,
        note="Flagged before publish",
        user=user,
    )
    assert bulk_out[0]["quality_review"]["stale"] is False

    first_row = HarnessScenarioQualityReview.no_workspace_objects.get(
        environment=environment, scenario_key=first
    )
    second_row = HarnessScenarioQualityReview.no_workspace_objects.get(
        environment=environment, scenario_key=second
    )
    assert first_row.reviewed_digest.startswith("sha256:")
    assert second_row.reviewed_digest.startswith("sha256:")

    # Publishing v1 with the same content keeps first fresh; modifying second marks second stale.
    first_scenario_obj = HostedHarnessScenario.no_workspace_objects.get(
        job=environment, scenario_key=first
    )
    _add_active_suite_version(
        environment,
        1,
        {
            first: {
                "name": first_scenario_obj.name,
                "instruction": first_scenario_obj.instruction,
                "use_case": first_scenario_obj.use_case,
                "branch": first_scenario_obj.branch,
                "tests": first_scenario_obj.tests,
                "folder": first_scenario_obj.folder,
                "persona": first_scenario_obj.persona,
                "coverage": first_scenario_obj.coverage,
                "sub_goals": first_scenario_obj.sub_goals,
                "keywords": first_scenario_obj.keywords,
                "background_noise": first_scenario_obj.background_noise,
                "max_turns": first_scenario_obj.max_turns,
                "actors": first_scenario_obj.actors,
            },
            second: {"name": "two", "tests": "changed after review"},
        },
        user=user,
    )
    reviews = quality_selectors.quality_reviews_by_scenario(
        environment=environment, scenario_keys=[first, second]
    )
    assert reviews[first]["stale"] is False
    assert reviews[second]["stale"] is True

    # Resetting to unreviewed still clears reviewed_digest to "".
    harness_quality_review.set_quality_review(
        environment=environment,
        scenario_key=first,
        status=QualityReviewStatus.UNREVIEWED,
        user=user,
    )
    first_row.refresh_from_db()
    assert first_row.reviewed_digest == ""
