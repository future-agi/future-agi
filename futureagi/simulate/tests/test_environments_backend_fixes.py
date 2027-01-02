"""Regression tests for environments backend fixes: URL origin parsing, ready split board
and choose refusal, source-review and generation lock ordering, image-world build claim
ownership/expiry/bind recovery and list defer, pre-lock evidence archive reads with cheap
pre-storage refusals, and build attribution log fingerprint redaction."""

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

from model_hub.models.ai_model import AIModel
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessImageWorldInspection,
    HarnessSourceReview,
    HarnessSourceScenarioGeneration,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services import (
    harness_image_worlds,
    harness_source_generation,
)
from simulate.services import harness_source_reviews as source_reviews
from simulate.services.evidence_import import add_to_suite
from simulate.services.harness_image_worlds import (
    REVIEW_SECTIONS,
    bind_image_world_build,
    claim_image_world_build,
    effective_inspection_status,
    list_inspections_for_scope,
    release_image_world_claim,
    review_image_world,
)
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.locked_versions import (
    choose_split,
    split_board,
)
from simulate.services.harness_versioning.release_versions import land_release_pair
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _emit_attribution_side_effects
from simulate.services.url_gym import (
    _validate_extra_origin,
    _validate_https_public_url,
    validate_website_source,
)
from simulate.tests.test_evidence_drafts import _certifies
from simulate.tests.test_harness_compositions import _hosted, _sha
from simulate.tests.test_harness_ready_locks import _keys as _ready_keys
from simulate.tests.test_harness_ready_locks import _suite as _ready_suite
from simulate.tests.test_harness_ready_locks import _system_environment
from simulate.tests.test_harness_versioning_backfill import _RealisticStorage
from simulate.tests.test_harness_versioning_rollback import _built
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
# Point 9: Source review & generation canonical lock ordering
# ---------------------------------------------------------------------------


def test_source_review_find_lock_record_acceptance_and_generation_apply_lock_order(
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
    generation = HarnessSourceScenarioGeneration.objects.create(
        review=review,
        reviewer=user,
        state=HarnessSourceScenarioGeneration.State.RUNNING,
        requested_count=1,
        source_digest="sha256:" + "a" * 64,
        basis={"stale": True},
    )
    job_table = HostedHarnessJob._meta.db_table
    review_table = HarnessSourceReview._meta.db_table
    gen_table = HarnessSourceScenarioGeneration._meta.db_table
    scope = {
        "organization_id": user.organization_id,
        "workspace_id": workspace.id,
    }

    with CaptureQueriesContext(connection) as find_queries:
        with transaction.atomic():
            found = source_reviews._find(
                review.id, {**scope, "owner_id": owner.pk}, lock=True
            )
            assert found.owner.pk == owner.pk

    find_locks = [
        q["sql"] for q in find_queries.captured_queries if "FOR UPDATE" in q["sql"]
    ]
    assert len(find_locks) >= 2
    assert f'FROM "{job_table}"' in find_locks[0]
    assert f'FROM "{review_table}"' in find_locks[1]

    # _record_acceptance locks job before review.
    with CaptureQueriesContext(connection) as accept_queries:
        source_reviews._record_acceptance(
            review.id, "non-matching-attempt", user, {}, ({}, "")
        )

    accept_locks = [
        q["sql"] for q in accept_queries.captured_queries if "FOR UPDATE" in q["sql"]
    ]
    assert len(accept_locks) >= 2
    assert f'FROM "{job_table}"' in accept_locks[0]
    assert f'FROM "{review_table}"' in accept_locks[1]

    # _apply locks ONLY generation (OF self) before job, never locking review before job.
    with CaptureQueriesContext(connection) as apply_queries:
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_source_generation._apply(
                generation.id, b"", "sha256:" + "b" * 64, []
            )
    assert exc_info.value.code == "source_generation_stale"

    apply_locks = [
        q["sql"] for q in apply_queries.captured_queries if "FOR UPDATE" in q["sql"]
    ]
    assert len(apply_locks) >= 2
    assert f'FOR UPDATE OF "{gen_table}"' in apply_locks[0]
    assert f'FOR UPDATE OF "{review_table}"' not in apply_locks[0]
    assert f'FROM "{job_table}"' in apply_locks[1]

    # _record_acceptance locks via _base_manager so a soft-deleted owner does not raise DoesNotExist.
    HostedHarnessJob.no_workspace_objects.filter(pk=owner.pk).update(deleted=True)
    source_reviews._record_acceptance(
        review.id, "non-matching-attempt", user, {}, ({}, "")
    )


# ---------------------------------------------------------------------------
# Point 11 & 12b: Image World build claim ownership, expiry, bind recovery & list defer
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


def test_image_world_concurrent_claim_preserves_owner_and_release_guards_claim(
    organization, workspace, user, monkeypatch
) -> None:
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda *_args, **_kwargs: "fp-claim-guard",
    )
    row = _make_reviewed_image_world(organization, workspace, user)

    # Request A claims the inspection.
    build_a = claim_image_world_build(row, name="world_a")
    assert build_a.existing_job is None
    assert build_a.claim_updated_at is not None

    # Request B joins concurrently with a distinct name before Request A binds its design_job:
    # Request B must not overwrite Request A's updated_at token or name.
    build_b = claim_image_world_build(row, name="world_b")
    assert build_b.existing_job is None
    assert build_b.claim_updated_at is None
    row.refresh_from_db()
    assert row.name == "world_a"
    assert row.updated_at == build_a.claim_updated_at

    # Omitting claim_updated_at is a TypeError (required typed parameter).
    with pytest.raises(TypeError):
        release_image_world_claim(row)  # type: ignore[call-arg]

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


def test_image_world_expired_unbound_claim_can_be_taken_over(
    organization, workspace, user, monkeypatch
) -> None:
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda *_args, **_kwargs: "fp-expired-claim",
    )
    row = _make_reviewed_image_world(organization, workspace, user)

    build_a = claim_image_world_build(row, name="world_a")
    assert build_a.claim_updated_at is not None

    # Simulate Request A dying before bind_image_world_build or release_image_world_claim.
    claim_ttl = getattr(
        harness_image_worlds, "UNBOUND_BUILD_CLAIM_TTL", timedelta(minutes=10)
    )
    expired_ts = timezone.now() - claim_ttl - timedelta(seconds=5)
    HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
        updated_at=expired_ts
    )
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING
    assert row.design_job_id is None
    assert (
        effective_inspection_status(row) == HarnessImageWorldInspection.Status.INSPECTED
    )

    # Request B takes over the expired unbound claim and becomes the new owner.
    build_b = claim_image_world_build(row, name="world_b")
    assert build_b.existing_job is None
    assert build_b.claim_updated_at is not None
    assert build_b.claim_updated_at > expired_ts
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING
    assert row.name == "world_b"
    assert row.updated_at == build_b.claim_updated_at

    # Delayed release from lost Request A cannot clear Request B's taken-over claim.
    release_image_world_claim(row, claim_updated_at=expired_ts)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING

    # Request B can release its own taken-over claim cleanly.
    release_image_world_claim(row, claim_updated_at=build_b.claim_updated_at)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.INSPECTED


def test_image_world_review_succeeds_after_unbound_claim_expires_without_build_first(
    organization, workspace, user, monkeypatch
) -> None:
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda *_args, **_kwargs: "fp-review-after-ttl",
    )
    row = _make_reviewed_image_world(organization, workspace, user)

    build = claim_image_world_build(row, name="world_a")
    assert build.claim_updated_at is not None

    # Active unbound claim still blocks review edits.
    with pytest.raises(HostedHarnessError) as exc_info:
        review_image_world(row, section="tables", approved=False)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "build_in_progress"

    # Once UNBOUND_BUILD_CLAIM_TTL passes, a review tick heals and succeeds without Build first.
    claim_ttl = getattr(
        harness_image_worlds, "UNBOUND_BUILD_CLAIM_TTL", timedelta(minutes=10)
    )
    expired_ts = timezone.now() - claim_ttl - timedelta(seconds=5)
    HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
        updated_at=expired_ts
    )

    updated = review_image_world(row, section="tables", approved=False)
    row.refresh_from_db()
    assert updated.status == HarnessImageWorldInspection.Status.INSPECTED
    assert row.status == HarnessImageWorldInspection.Status.INSPECTED
    assert row.reviews["tables"] is False


def test_image_world_rebuild_lost_claim_freed_only_after_ttl(
    organization, workspace, user, monkeypatch
) -> None:
    monkeypatch.setattr(
        harness_image_worlds,
        "_validate_staged_inspection_schema",
        lambda *_args, **_kwargs: "fp-rebuild-ttl",
    )
    row = _make_reviewed_image_world(organization, workspace, user)
    claim_ttl = getattr(
        harness_image_worlds, "UNBOUND_BUILD_CLAIM_TTL", timedelta(minutes=10)
    )

    failed_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        terminal_at=timezone.now() - timedelta(hours=1),
        scenario_count=1,
        state=HostedHarnessJob.State.FAILED,
        payload={"metadata": {"design": {"name": row.name}}},
    )
    HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
        design_job=failed_job
    )
    row.refresh_from_db()

    # Rebuild claim leaves design_job pointing at the prior FAILED job with updated_at > terminal_at.
    build_a = claim_image_world_build(row, name="rebuild_a")
    assert build_a.claim_updated_at is not None
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING
    assert row.design_job_id == failed_job.id
    assert failed_job.terminal_at is not None
    assert row.updated_at > failed_job.terminal_at

    # Before UNBOUND_BUILD_CLAIM_TTL, the rebuild claim is NOT stale and stays locked.
    active_ts = timezone.now() - timedelta(minutes=2)
    HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
        updated_at=active_ts
    )
    row.refresh_from_db()
    assert (
        effective_inspection_status(row) == HarnessImageWorldInspection.Status.BUILDING
    )
    with pytest.raises(HostedHarnessError) as active_exc:
        review_image_world(row, section="tables", approved=False)
    assert active_exc.value.status_code == 409
    assert active_exc.value.code == "build_in_progress"

    build_join = claim_image_world_build(row, name="rebuild_join")
    assert build_join.existing_job is None
    assert build_join.claim_updated_at is None
    row.refresh_from_db()
    assert row.name == "rebuild_a"
    assert row.updated_at == active_ts

    # If the rebuild claim expires between Block 1 and Block 2 of claim_image_world_build,
    # Block 2 heals and takes over cleanly without raising 409 inspection_changed.
    fake_now = [active_ts + claim_ttl - timedelta(seconds=1)]

    def _validate_crossing_ttl(*_args, **_kwargs) -> str:
        fake_now[0] = active_ts + claim_ttl + timedelta(seconds=1)
        return "fp-rebuild-mid-window"

    with (
        patch.object(
            harness_image_worlds,
            "_validate_staged_inspection_schema",
            side_effect=_validate_crossing_ttl,
        ),
        patch.object(
            harness_image_worlds.timezone,
            "now",
            side_effect=lambda: fake_now[0],
        ),
    ):
        build_mid = claim_image_world_build(row, name="rebuild_mid")
    assert build_mid.existing_job is None
    assert build_mid.claim_updated_at is not None
    assert build_mid.claim_updated_at > active_ts
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING
    assert row.name == "rebuild_mid"

    # After UNBOUND_BUILD_CLAIM_TTL, the lost rebuild claim is freed for both review and takeover.
    expired_ts = timezone.now() - claim_ttl - timedelta(seconds=5)
    assert expired_ts > failed_job.terminal_at
    HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
        updated_at=expired_ts
    )
    row.refresh_from_db()
    assert (
        effective_inspection_status(row) == HarnessImageWorldInspection.Status.INSPECTED
    )

    reviewed = review_image_world(row, section="tables", approved=False)
    assert reviewed.status == HarnessImageWorldInspection.Status.INSPECTED
    assert reviewed.reviews["tables"] is False

    review_image_world(row, section="tables", approved=True)
    HarnessImageWorldInspection.no_workspace_objects.filter(pk=row.pk).update(
        status=HarnessImageWorldInspection.Status.BUILDING,
        design_job=failed_job,
        updated_at=expired_ts,
    )
    row.refresh_from_db()

    build_c = claim_image_world_build(row, name="rebuild_c")
    assert build_c.existing_job is None
    assert build_c.claim_updated_at is not None
    assert build_c.claim_updated_at > expired_ts
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING
    assert row.name == "rebuild_c"
    assert row.updated_at == build_c.claim_updated_at

    release_image_world_claim(row, claim_updated_at=expired_ts)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.BUILDING

    release_image_world_claim(row, claim_updated_at=build_c.claim_updated_at)
    row.refresh_from_db()
    assert row.status == HarnessImageWorldInspection.Status.INSPECTED


def test_bind_image_world_build_restores_building_from_inspected_for_active_job(
    organization, workspace, user
) -> None:
    row = _make_reviewed_image_world(organization, workspace, user)
    assert row.status == HarnessImageWorldInspection.Status.INSPECTED

    active_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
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
        payload={"metadata": {"design": {"name": row.name}}},
    )

    bound = bind_image_world_build(row, active_job)
    row.refresh_from_db()
    assert bound.design_job_id == active_job.id
    assert row.design_job_id == active_job.id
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
# Point 13: Evidence import add_to_suite checks cheap refusals & reads archives before job lock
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

    # Cheap refusals must fail BEFORE reading proposal archives from object storage.
    with pytest.raises(HostedHarnessError) as draft_changed_exc:
        add_to_suite(
            evidence_import,
            [str(case.id)],
            expected={"suite": drafts.DraftRef(id=str(uuid.uuid4()), revision=99)},
            idempotency_key=f"draft-changed-{uuid.uuid4().hex}",
            user=user,
        )
    assert draft_changed_exc.value.code == "draft_changed"
    assert events == []

    EvidenceImportCase.objects.filter(pk=case.pk).update(
        environment_hash="sha256:" + "0" * 64
    )
    with pytest.raises(HostedHarnessError) as stale_exc:
        add_to_suite(
            evidence_import,
            [str(case.id)],
            expected={},
            idempotency_key=f"stale-{uuid.uuid4().hex}",
            user=user,
        )
    assert stale_exc.value.code == "evidence_draft_stale"
    assert events == []

    EvidenceImportCase.objects.filter(pk=case.pk).update(
        environment_hash=environment.environment_version.hash
    )
    EvidenceImport._base_manager.filter(pk=evidence_import.pk).update(deleted=True)
    with pytest.raises(HostedHarnessError) as not_found_exc:
        add_to_suite(
            evidence_import,
            [str(case.id)],
            expected={},
            idempotency_key=f"deleted-{uuid.uuid4().hex}",
            user=user,
        )
    assert not_found_exc.value.status_code == 404
    assert events == []

    # Happy path: read proposal archives BEFORE acquiring the HostedHarnessJob lock.
    EvidenceImport._base_manager.filter(pk=evidence_import.pk).update(deleted=False)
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
