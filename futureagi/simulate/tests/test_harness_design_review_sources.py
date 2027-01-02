import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import HarnessSourceReview, HostedHarnessJob
from simulate.services import harness_source_reviews as reviews
from simulate.services.harness_build_retry import retry_failed_build, retryable
from simulate.services.harness_design_review import (
    APPROVED,
    AWAITING_APPROVAL,
    AWAITING_STAGE,
    READING,
    READING_STAGE,
    _write,
    create_design_review,
    fail_design_reading,
    stored_review,
)
from simulate.services.harness_designs import store_design_document
from simulate.services.harness_environment import filter_for_list, status_for
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_harness_design_review import CONTRACT
from simulate.tests.test_harness_provider import _v1_payload
from simulate.tests.test_harness_source_reviews import (  # noqa: F401
    _storage_fixture,
    mock_processor,
)

URL = "/simulate/api/harness-environments/{}/design-review/"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
RUNNING = "simulate.temporal.client.hosted_harness_gateway_workflow_running"
AUTHORING = "simulate.services.harness_usage.require_harness_authoring"
SCHEDULE = "simulate.tasks.harness_agent_versions.schedule_design_reading"
CODING_AGENT_KEY = "simulate.selectors.held_back.coding_agent_key"
BASE_URL = "https://platform.example.com"


@pytest.fixture(autouse=True)
def old_workflow_closed():
    """A stopped build's previous gateway workflow has returned unless a test says not."""
    with patch(RUNNING, return_value=False) as running:
        yield running


@pytest.fixture
def client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


SCHEMA = {"fields": [{"name": "rule", "data_type": "string", "required": False}]}


@pytest.fixture(autouse=True)
def inferred_schema(mock_processor, monkeypatch):  # noqa: F811
    execute = reviews.sources.execute_source_request

    def with_schema(payload):
        return execute({"destination_schema": SCHEMA, **payload})

    monkeypatch.setattr(reviews.sources, "execute_source_request", with_schema)


@pytest.fixture
def documents(user, workspace, _storage_fixture):  # noqa: F811
    return [
        store_design_document(
            user.organization,
            workspace,
            user,
            name=name,
            body=b"Refunds need a receipt.",
        )
        for name in ("guest-policy.txt", "rates.txt")
    ]


def _request(user, workspace):
    return SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )


def _sourced_build(user, workspace, documents, *, design=AWAITING_APPROVAL):
    selection = {
        "document_ids": [str(one.id) for one in documents],
        "document_purposes": {},
        "knowledge_base": [],
    }
    payload = _v1_payload(scenario_count=3)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "build_source_selection": selection,
    }
    job, _ = create_hosted_job(
        user.organization,
        payload,
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.RECEIVED,
    )
    if design == READING:
        _write(job, {"status": READING, "agent_version_id": None})
        job.current_stage = "understanding_agent"
        job.save(update_fields=["payload", "current_stage", "updated_at"])
    else:
        create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)
    reviews.create_review(
        _request(user, workspace),
        scope={"kind": "build_job", "id": str(job.id)},
        idempotency_key="build-selection",
        **selection,
    )
    job.refresh_from_db()
    return job


def _row(job):
    return HarnessSourceReview.objects.get(
        pk=job.payload["metadata"]["source_review_id"]
    )


def _post(client, workspace, path, body=None):
    return client.post(
        path, body or {}, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )


def _revision(client, workspace, job):
    return client.get(URL.format(job.id), HTTP_X_WORKSPACE_ID=str(workspace.id)).json()[
        "revision"
    ]


def _sources_body(row, key="approve-1"):
    return {
        "review_id": str(row.id),
        "expected_revision": row.revision,
        "expected_draft_digest": row.draft_digest,
        "expected_schema_digest": row.basis["schema_digest"],
        "decisions": {},
        "idempotency_key": key,
    }


def _approve(client, workspace, job, sources=None, revision=None):
    body = {"revision": revision or _revision(client, workspace, job)}
    if sources is not None:
        body["sources"] = sources
    return _post(client, workspace, URL.format(job.id) + "approve/", body)


@pytest.mark.django_db
class TestBothReadings:
    def test_the_sources_are_read_while_the_design_waits(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)

        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
        )
        assert stored_review(job)["status"] == AWAITING_APPROVAL
        assert _row(job).state == HarnessSourceReview.State.READY
        assert mock_processor == ["prepare"]

    def test_the_sources_are_read_while_the_agent_is_still_read(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents, design=READING)

        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            "understanding_agent",
        )
        assert _row(job).state == HarnessSourceReview.State.READY

    def test_the_job_read_names_each_source(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)

        metadata = serialize_job(job)["job"]["metadata"]
        assert metadata["review_sources"] == [
            {"key": f"document:{one.id}", "kind": "document", "name": one.name}
            for one in documents
        ]
        assert metadata["source_review"]["state"] == "ready"


@pytest.mark.django_db
class TestStatus:
    def _listed(self, job, status):
        return filter_for_list(
            HostedHarnessJob.no_workspace_objects.filter(id=job.id), status=status
        ).exists()

    def test_a_design_waiting_on_its_sources_reads_as_reading(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        HarnessSourceReview.objects.filter(pk=_row(job).pk).update(
            state=HarnessSourceReview.State.READING,
            draft_digest="",
            preview={},
        )

        assert status_for(job) == "reading_sources"
        assert self._listed(job, "reading_sources")
        assert not self._listed(job, "reading")
        assert not self._listed(job, "awaiting_approval")
        assert not self._listed(job, "building")

    def test_a_failed_source_read_blocks_awaiting_approval_across_all_surfaces(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_environment import (
            annotate_for_list,
            environment_detail,
            environment_rows,
            listed_status_counts,
        )
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        HarnessSourceReview.objects.filter(pk=row.pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            preview={
                "sources": [],
                "diagnostics": [
                    {
                        "code": "source_parse_failed",
                        "severity": "blocking",
                        "span": {"source_id": f"src_{documents[0].id.hex}"},
                        "message": "This PDF couldn't be read. Export or save it as a standard PDF and upload it again.",
                    }
                ],
            },
        )

        assert status_for(job) == "source_failed"
        assert self._listed(job, "source_failed")
        assert not self._listed(job, "needs_input")
        assert not self._listed(job, "needs_review")
        assert not self._listed(job, "awaiting_approval")
        assert not self._listed(job, "reading")

        qs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
        counts, _ = listed_status_counts(qs)
        assert counts["source_failed"] == 1
        assert counts["needs_input"] == 0
        assert counts["needs_review"] == 0
        assert counts["awaiting_approval"] == 0
        assert counts["reading"] == 0
        assert sum(counts.values()) == 1

        listed = environment_rows(list(annotate_for_list(qs)))[0]
        assert (listed["status"], listed["stage"]) == (
            "source_failed",
            "source_read_failed",
        )

        detail = environment_detail(job)
        assert (detail["overview"]["status"], detail["overview"]["stage"]) == (
            "source_failed",
            "source_read_failed",
        )

        serialized = serialize_job(job)
        assert serialized["status"]["stage"] == "source_read_failed"
        sr_meta = serialized["job"]["metadata"]["source_review"]
        assert sr_meta["state"] == "needs_repair"
        assert sr_meta["applying"] is False
        assert sr_meta["failed"] is True
        assert sr_meta["blocking_codes"] == ["source_parse_failed"]
        # Top-level job.source_review preserves the strict 5-field OpenAPI contract.
        assert set(serialized["job"]["source_review"]) == {
            "id",
            "state",
            "revision",
            "draft_digest",
            "schema_digest",
        }

    def test_reading_sources_reports_reading_sources_stage_across_all_surfaces(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_environment import (
            annotate_for_list,
            environment_detail,
            environment_rows,
            listed_status_counts,
        )
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)
        # Initial read after _stage() has a non-empty staged_digest but empty draft_digest & preview.
        HarnessSourceReview.objects.filter(pk=_row(job).pk).update(
            state=HarnessSourceReview.State.READING,
            staged_digest="e" * 64,
            draft_digest="",
            preview={},
        )

        qs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
        counts, _ = listed_status_counts(qs)
        assert counts["reading_sources"] == 1
        assert counts["applying_sources"] == 0
        assert counts["reading"] == 0
        assert counts["awaiting_approval"] == 0
        assert sum(counts.values()) == 1

        listed = environment_rows(list(annotate_for_list(qs)))[0]
        assert (listed["status"], listed["stage"]) == (
            "reading_sources",
            "reading_sources",
        )

        detail = environment_detail(job)
        assert (detail["overview"]["status"], detail["overview"]["stage"]) == (
            "reading_sources",
            "reading_sources",
        )

        serialized = serialize_job(job)
        assert serialized["status"]["stage"] == "reading_sources"
        assert serialized["job"]["metadata"]["source_review"]["state"] == "reading"
        assert serialized["job"]["metadata"]["source_review"]["applying"] is False
        assert serialized["job"]["metadata"]["source_review"]["failed"] is False

    def test_applying_source_changes_reports_applying_sources_across_all_surfaces(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        from simulate.services.harness_environment import (
            annotate_for_list,
            environment_detail,
            environment_rows,
            listed_status_counts,
        )
        from simulate.services.harness_provider import serialize_job

        source_id = f"src_{documents[0].id.hex}"
        inner = reviews.sources.execute_source_request
        calls = {"prepare": 0}

        def prepare_with_privacy_first(payload):
            result = inner(payload)
            if payload.get("operation") == "prepare":
                calls["prepare"] += 1
                if calls["prepare"] == 1:
                    result["result"]["draft"]["diagnostics"] = [
                        {
                            "code": "source_privacy_unresolved",
                            "severity": "blocking",
                            "span": {"source_id": source_id, "page": 1},
                        }
                    ]
            return result

        with patch.object(
            reviews.sources, "execute_source_request", prepare_with_privacy_first
        ):
            job = _sourced_build(user, workspace, documents)
        row = _row(job)
        assert row.state == HarnessSourceReview.State.NEEDS_REPAIR
        assert status_for(job) == "needs_review"

        dispatched = []
        with (
            patch.object(
                reviews,
                "dispatch_preparation",
                side_effect=lambda *args: dispatched.append(args),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            reviews.reprepare_review(
                _request(user, workspace),
                row.id,
                expected_revision=row.revision,
                idempotency_key="apply-privacy-1",
                keep_text_sources=[source_id],
            )
        assert len(dispatched) == 1

        qs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
        assert status_for(job) == "applying_sources"
        assert self._listed(job, "applying_sources")
        assert not self._listed(job, "reading_sources")
        assert not self._listed(job, "reading")
        assert not self._listed(job, "awaiting_approval")

        counts, _ = listed_status_counts(qs)
        assert counts["applying_sources"] == 1
        assert counts["reading_sources"] == 0
        assert counts["reading"] == 0
        assert counts["awaiting_approval"] == 0
        assert sum(counts.values()) == 1

        listed = environment_rows(list(annotate_for_list(qs)))[0]
        assert (listed["status"], listed["stage"]) == (
            "applying_sources",
            "applying_sources",
        )
        detail = environment_detail(job)
        assert (detail["overview"]["status"], detail["overview"]["stage"]) == (
            "applying_sources",
            "applying_sources",
        )
        serialized = serialize_job(job)
        assert serialized["status"]["stage"] == "applying_sources"
        sr_meta = serialized["job"]["metadata"]["source_review"]
        assert sr_meta["state"] == "reading"
        assert sr_meta["applying"] is True
        assert sr_meta["failed"] is False
        assert set(serialized["job"]["source_review"]) == {
            "id",
            "state",
            "revision",
            "draft_digest",
            "schema_digest",
        }

        # Once preparation settles to ready, status and stage return to awaiting_approval.
        reviews.process_preparation(row.id)
        assert status_for(job) == "awaiting_approval"
        assert self._listed(job, "awaiting_approval")
        assert not self._listed(job, "applying_sources")
        settled = serialize_job(job)
        assert settled["status"]["stage"] == AWAITING_STAGE
        assert settled["job"]["metadata"]["source_review"]["applying"] is False

    def test_repairable_source_review_reports_source_needs_repair_stage(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_environment import (
            annotate_for_list,
            environment_detail,
            environment_rows,
            listed_status_counts,
        )
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)
        HarnessSourceReview.objects.filter(pk=_row(job).pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            preview={
                "sources": [],
                "diagnostics": [
                    {
                        "code": "source_privacy_unresolved",
                        "severity": "blocking",
                        "span": {"source_id": f"src_{documents[0].id.hex}", "page": 1},
                    }
                ],
            },
        )

        qs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
        assert status_for(job) == "needs_review"
        assert self._listed(job, "needs_review")
        assert not self._listed(job, "source_failed")
        assert not self._listed(job, "needs_input")
        assert not self._listed(job, "awaiting_approval")
        counts, _ = listed_status_counts(qs)
        assert counts["needs_review"] == 1
        assert counts["source_failed"] == 0
        assert counts["needs_input"] == 0
        assert sum(counts.values()) == 1
        listed = environment_rows(list(annotate_for_list(qs)))[0]
        assert (listed["status"], listed["stage"]) == (
            "needs_review",
            "source_needs_repair",
        )
        detail = environment_detail(job)
        assert (detail["overview"]["status"], detail["overview"]["stage"]) == (
            "needs_review",
            "source_needs_repair",
        )
        serialized = serialize_job(job)
        assert serialized["status"]["stage"] == "source_needs_repair"
        assert serialized["job"]["metadata"]["source_review"]["applying"] is False
        assert serialized["job"]["metadata"]["source_review"]["failed"] is False
        assert serialized["job"]["metadata"]["source_review"]["blocking_codes"] == [
            "source_privacy_unresolved"
        ]

    @pytest.mark.parametrize("flow", ["non_design_build", "design", "customize"])
    def test_all_source_review_flows_block_awaiting_approval_while_reading_or_failed(
        self,
        flow,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_designs import AWAITING_REVIEW
        from simulate.services.harness_environment import (
            annotate_for_list,
            environment_rows,
            listed_status_counts,
        )
        from simulate.services.harness_provider import serialize_job

        selection = {
            "document_ids": [str(documents[0].id)],
            "document_purposes": {},
            "knowledge_base": [],
        }
        metadata = {}
        if flow == "non_design_build":
            metadata["build_source_selection"] = selection
            owner_kind = HarnessSourceReview.Owner.BUILD_JOB
        elif flow == "design":
            metadata["design"] = {"name": "desk"}
            metadata["design_source_selection"] = selection
            owner_kind = HarnessSourceReview.Owner.DESIGN
        else:
            metadata["design"] = {"name": "copy"}
            metadata["customization"] = {"source": {"environment_name": "base"}}
            metadata["design_source_selection"] = selection
            owner_kind = HarnessSourceReview.Owner.DESIGN
        payload = {**_v1_payload(scenario_count=3), "metadata": metadata}
        job, _ = create_hosted_job(
            user.organization,
            payload,
            idempotency_key=uuid.uuid4().hex,
            workspace=workspace,
            state=HostedHarnessJob.State.QUEUED,
        )
        job.current_stage = AWAITING_REVIEW
        job.save(update_fields=["current_stage", "updated_at"])
        review = HarnessSourceReview.objects.create(
            organization=user.organization,
            workspace=workspace,
            owner=job,
            owner_kind=owner_kind,
            state=HarnessSourceReview.State.READING,
            basis={"revision": 1, "schema_digest": None},
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        job.payload["metadata"]["source_review_id"] = str(review.id)
        job.save(update_fields=["payload", "updated_at"])
        qs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)

        # Reading (initial read)
        assert status_for(job) == "reading_sources"
        assert self._listed(job, "reading_sources")
        assert not self._listed(job, "reading")
        assert not self._listed(job, "awaiting_approval")
        assert listed_status_counts(qs)[0]["reading_sources"] == 1
        assert environment_rows(list(annotate_for_list(qs)))[0]["status"] == (
            "reading_sources"
        )
        assert environment_rows(list(annotate_for_list(qs)))[0]["stage"] == (
            "reading_sources"
        )
        assert serialize_job(job)["status"]["stage"] == "reading_sources"
        assert (
            serialize_job(job)["job"]["metadata"]["source_review"]["applying"] is False
        )

        # Applying changes (reprepare in flight)
        HarnessSourceReview.objects.filter(pk=review.pk).update(
            state=HarnessSourceReview.State.READING,
            preview={"sources": [{"pin": {"source_id": f"src_{documents[0].id.hex}"}}]},
        )
        assert status_for(job) == "applying_sources"
        assert self._listed(job, "applying_sources")
        assert not self._listed(job, "reading_sources")
        assert not self._listed(job, "awaiting_approval")
        assert listed_status_counts(qs)[0]["applying_sources"] == 1
        assert environment_rows(list(annotate_for_list(qs)))[0]["status"] == (
            "applying_sources"
        )
        assert environment_rows(list(annotate_for_list(qs)))[0]["stage"] == (
            "applying_sources"
        )
        assert serialize_job(job)["status"]["stage"] == "applying_sources"
        assert (
            serialize_job(job)["job"]["metadata"]["source_review"]["applying"] is True
        )

        # Failed read
        HarnessSourceReview.objects.filter(pk=review.pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            draft_digest="",
            preview={
                "diagnostics": [
                    {
                        "code": "source_no_extractable_text",
                        "severity": "blocking",
                        "span": {},
                    }
                ]
            },
        )
        assert status_for(job) == "source_failed"
        assert self._listed(job, "source_failed")
        assert not self._listed(job, "needs_input")
        assert not self._listed(job, "awaiting_approval")
        assert listed_status_counts(qs)[0]["source_failed"] == 1
        assert environment_rows(list(annotate_for_list(qs)))[0]["status"] == (
            "source_failed"
        )
        assert environment_rows(list(annotate_for_list(qs)))[0]["stage"] == (
            "source_read_failed"
        )
        assert serialize_job(job)["status"]["stage"] == "source_read_failed"

        # Repairable (needs_review)
        HarnessSourceReview.objects.filter(pk=review.pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            draft_digest="sha256:" + "b" * 64,
            preview={
                "diagnostics": [
                    {
                        "code": "source_privacy_unresolved",
                        "severity": "blocking",
                        "span": {"source_id": f"src_{documents[0].id.hex}"},
                    }
                ]
            },
        )
        assert status_for(job) == "needs_review"
        assert self._listed(job, "needs_review")
        assert not self._listed(job, "source_failed")
        assert not self._listed(job, "awaiting_approval")
        assert listed_status_counts(qs)[0]["needs_review"] == 1
        assert environment_rows(list(annotate_for_list(qs)))[0]["status"] == (
            "needs_review"
        )
        assert environment_rows(list(annotate_for_list(qs)))[0]["stage"] == (
            "source_needs_repair"
        )
        assert serialize_job(job)["status"]["stage"] == "source_needs_repair"

        # Ready
        HarnessSourceReview.objects.filter(pk=review.pk).update(
            state=HarnessSourceReview.State.READY,
            draft_digest="sha256:" + "a" * 64,
            preview={"diagnostics": []},
        )
        assert status_for(job) == "awaiting_approval"
        assert self._listed(job, "awaiting_approval")
        assert listed_status_counts(qs)[0]["awaiting_approval"] == 1
        expected_ready_stage = (
            "awaiting_approval" if flow == "design" else AWAITING_REVIEW
        )
        assert serialize_job(job)["status"]["stage"] == expected_ready_stage

        # Accepting (after approve)
        HarnessSourceReview.objects.filter(pk=review.pk).update(
            state=HarnessSourceReview.State.ACCEPTING,
        )
        assert status_for(job) == "building"
        assert self._listed(job, "building")
        assert not self._listed(job, "awaiting_approval")
        assert serialize_job(job)["status"]["stage"] == AWAITING_REVIEW

    def test_superseded_failed_review_does_not_shadow_active_ready_review(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_environment import (
            annotate_for_list,
            environment_rows,
        )
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)
        # An older superseded row left in NEEDS_REPAIR must not block the active READY row.
        HarnessSourceReview.objects.create(
            organization=user.organization,
            workspace=workspace,
            owner=job,
            owner_kind=HarnessSourceReview.Owner.BUILD_JOB,
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            idempotency_key="superseded-old",
            basis={"revision": 1, "schema_digest": None},
            expires_at=timezone.now() + timedelta(minutes=30),
            preview={
                "diagnostics": [
                    {"code": "source_parse_failed", "severity": "blocking", "span": {}}
                ]
            },
        )

        qs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
        assert status_for(job) == "awaiting_approval"
        assert self._listed(job, "awaiting_approval")
        assert not self._listed(job, "source_failed")
        assert not self._listed(job, "needs_input")
        listed = environment_rows(list(annotate_for_list(qs)))[0]
        assert (listed["status"], listed["stage"]) == (
            "awaiting_approval",
            AWAITING_STAGE,
        )
        assert serialize_job(job)["status"]["stage"] == AWAITING_STAGE

    def test_review_sources_exposes_policy_purpose_when_selected(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)
        job.payload["metadata"]["build_source_selection"]["document_purposes"] = {
            str(documents[0].id): "policy"
        }
        job.save(update_fields=["payload", "updated_at"])

        review_sources = serialize_job(job)["job"]["metadata"]["review_sources"]
        assert review_sources == [
            {
                "key": f"document:{documents[0].id}",
                "kind": "document",
                "name": documents[0].name,
                "purpose": "policy",
            },
            {
                "key": f"document:{documents[1].id}",
                "kind": "document",
                "name": documents[1].name,
            },
        ]

    def test_both_read_waits_for_approval(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)

        assert status_for(job) == "awaiting_approval"
        assert self._listed(job, "awaiting_approval")
        assert not self._listed(job, "reading")

    def test_the_agent_still_read_reads_as_reading(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents, design=READING)

        assert status_for(job) == "reading"
        assert self._listed(job, "reading")


@pytest.mark.django_db
class TestApprove:
    def test_accepting_the_sources_alone_is_refused(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        row = _row(job)

        with (
            patch(START) as start,
            pytest.raises(reviews.HostedHarnessError) as refused,
        ):
            reviews.accept_review(
                _request(user, workspace),
                row.id,
                **{
                    key: value
                    for key, value in _sources_body(row).items()
                    if key != "review_id"
                },
            )

        assert refused.value.code == "source_review_stale"
        job.refresh_from_db()
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
        )
        assert _row(job).state == HarnessSourceReview.State.READY
        start.assert_not_called()

    def test_approve_cannot_accept_another_builds_source_review(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        other = _sourced_build(user, workspace, documents)
        other_row = _row(other)
        revision = _revision(client, workspace, other)
        inner = reviews.sources.execute_source_request

        def refuse(payload):
            if payload["operation"] == "accept":
                raise OSError("down")
            return inner(payload)

        with (
            patch.object(reviews.sources, "execute_source_request", refuse),
            patch(START),
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = _approve(
                client, workspace, other, _sources_body(other_row), revision
            )
        assert first.status_code == 200, first.content
        stuck = _row(other)
        assert stuck.state == HarnessSourceReview.State.READY

        mine = _sourced_build(user, workspace, documents)
        with patch(START), django_capture_on_commit_callbacks(execute=True):
            response = _approve(client, workspace, mine, _sources_body(stuck, "x-1"))

        stuck.refresh_from_db()
        mine.refresh_from_db()
        assert response.status_code == 409, response.content
        assert response.json()["error"] == "design_sources_mismatch"
        assert stuck.state != HarnessSourceReview.State.ACCEPTED
        assert (mine.state, mine.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
        )

    def test_one_approve_accepts_the_sources_and_builds_once(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        job = _sourced_build(user, workspace, documents)
        row = _row(job)

        with patch(START) as start, django_capture_on_commit_callbacks(execute=True):
            response = _approve(client, workspace, job, _sources_body(row))

        assert response.status_code == 200, response.content
        assert response.json()["status"] == APPROVED
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert job.current_stage == "queued"
        assert stored_review(job)["status"] == APPROVED
        assert stored_review(job)["approved_by"]["id"] == str(user.pk)
        pin = job.payload["metadata"]["build_source_pin"]
        assert pin["review_id"] == str(row.id)
        assert _row(job).state == HarnessSourceReview.State.ACCEPTED
        start.assert_called_once()
        assert start.call_args.args[0] == str(job.id)
        assert mock_processor == ["prepare", "accept"]

    def test_approve_without_the_sources_is_refused(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)

        with patch(START) as start:
            response = _approve(client, workspace, job)

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "design_sources_unreviewed"
        job.refresh_from_db()
        assert stored_review(job)["status"] == AWAITING_APPROVAL
        start.assert_not_called()

    def test_approve_waits_for_sources_still_read(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        body = _sources_body(row)
        HarnessSourceReview.objects.filter(pk=row.pk).update(
            state=HarnessSourceReview.State.READING
        )

        with patch(START) as start:
            response = _approve(client, workspace, job, body)

        assert response.status_code == 409, response.content
        job.refresh_from_db()
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
        )
        assert stored_review(job)["status"] == AWAITING_APPROVAL
        start.assert_not_called()

    def test_approve_waits_for_the_agent_still_read(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents, design=READING)

        with patch(START) as start:
            response = _approve(
                client, workspace, job, _sources_body(_row(job)), revision="a" * 64
            )

        assert response.status_code == 404, response.content
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.RECEIVED
        assert _row(job).state == HarnessSourceReview.State.READY
        start.assert_not_called()

    def test_a_stale_source_revision_keeps_the_design_waiting(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        body = {**_sources_body(_row(job)), "expected_revision": 1}

        with patch(START) as start:
            response = _approve(client, workspace, job, body)

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "source_review_stale"
        job.refresh_from_db()
        assert (job.state, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_APPROVAL,
        )
        start.assert_not_called()

    def test_a_failed_read_blocks_approve_until_it_is_tried_again(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        with patch.object(
            reviews.sources,
            "prepare_draft",
            side_effect=OSError("source processor down"),
        ):
            job = _sourced_build(user, workspace, documents)
        row = _row(job)
        assert row.state == HarnessSourceReview.State.NEEDS_REPAIR
        codes = [one["code"] for one in row.preview["diagnostics"]]
        assert codes == ["source_processor_unavailable"]

        with patch(START) as start:
            refused = _approve(
                client,
                workspace,
                job,
                {
                    **_sources_body(row),
                    "expected_draft_digest": "sha256:" + "b" * 64,
                    "expected_schema_digest": "sha256:" + "c" * 64,
                },
            )
        assert refused.status_code == 409, refused.content
        start.assert_not_called()

        retried = _post(client, workspace, URL.format(job.id) + "sources/retry/")
        assert retried.status_code == 200, retried.content
        assert retried.json()["source_review_id"] == str(row.id)
        assert _row(job).state == HarnessSourceReview.State.READY

    def test_retry_rereads_a_parser_failed_source_that_produced_a_draft_digest(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_environment import environment_detail
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        # Simulate a PDF parse failure where ALK returned a draft (non-empty draft_digest
        # and staged_digest) containing a blocking source_parse_failed diagnostic.
        HarnessSourceReview.objects.filter(pk=row.pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            draft_digest="sha256:" + "d" * 64,
            staged_digest="e" * 64,
            preview={
                "sources": [],
                "diagnostics": [
                    {
                        "code": "source_parse_failed",
                        "severity": "blocking",
                        "span": {"source_id": f"src_{documents[0].id.hex}"},
                        "message": "This PDF couldn't be read. Export or save it as a standard PDF and upload it again.",
                    }
                ],
            },
        )
        assert status_for(job) == "source_failed"
        assert serialize_job(job)["status"]["stage"] == "source_read_failed"

        dispatched = []
        with patch.object(
            reviews,
            "dispatch_preparation",
            side_effect=lambda *args: dispatched.append(args),
        ):
            retried = _post(client, workspace, URL.format(job.id) + "sources/retry/")

        assert retried.status_code == 200, retried.content
        assert retried.json()["source_review_id"] == str(row.id)
        # While retry_sources is in flight, it reports reading_sources (not applying_sources).
        in_flight = serialize_job(job)
        assert status_for(job) == "reading_sources"
        assert in_flight["status"]["stage"] == "reading_sources"
        assert in_flight["job"]["metadata"]["source_review"]["applying"] is False

        reviews.process_preparation(row.id)
        refreshed = _row(job)
        assert refreshed.state == HarnessSourceReview.State.READY
        assert refreshed.revision > row.revision
        assert status_for(job) == "awaiting_approval"
        assert serialize_job(job)["status"]["stage"] == AWAITING_STAGE
        assert environment_detail(job)["overview"]["status"] == "awaiting_approval"

    def test_removing_last_failed_source_returns_immediately_to_awaiting_approval(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.harness_environment import environment_detail
        from simulate.services.harness_provider import serialize_job

        job = _sourced_build(user, workspace, documents[:1])
        HarnessSourceReview.objects.filter(pk=_row(job).pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            preview={
                "diagnostics": [
                    {
                        "code": "source_no_extractable_text",
                        "severity": "blocking",
                        "span": {"source_id": f"src_{documents[0].id.hex}"},
                    }
                ]
            },
        )
        assert status_for(job) == "source_failed"
        assert serialize_job(job)["status"]["stage"] == "source_read_failed"

        removed = _post(
            client,
            workspace,
            URL.format(job.id) + "sources/remove/",
            {"key": f"document:{documents[0].id}"},
        )

        assert removed.status_code == 200, removed.content
        assert removed.json()["source_review_id"] is None
        job.refresh_from_db()
        assert status_for(job) == "awaiting_approval"
        assert serialize_job(job)["status"]["stage"] == AWAITING_STAGE
        assert environment_detail(job)["overview"]["status"] == "awaiting_approval"
        assert environment_detail(job)["overview"]["stage"] == AWAITING_STAGE

    def test_an_acceptance_that_failed_later_is_sent_again_by_the_same_approve(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        revision = _revision(client, workspace, job)
        inner = reviews.sources.execute_source_request

        def refuse(payload):
            if payload["operation"] == "accept":
                raise OSError("down")
            return inner(payload)

        with (
            patch.object(reviews.sources, "execute_source_request", refuse),
            patch(START) as start,
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = _approve(client, workspace, job, _sources_body(row), revision)
        assert first.status_code == 200, first.content
        job.refresh_from_db()
        assert (job.state, job.current_stage, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
            AWAITING_APPROVAL,
        )
        failed = _row(job)
        assert failed.state == HarnessSourceReview.State.READY
        assert failed.acceptance["error"] == "source_processor_unavailable"
        start.assert_not_called()

        with patch(START) as start, django_capture_on_commit_callbacks(execute=True):
            again = _approve(
                client, workspace, job, _sources_body(failed, "approve-2"), revision
            )

        assert again.status_code == 200, again.content
        job.refresh_from_db()
        assert job.current_stage == "queued"
        assert _row(job).state == HarnessSourceReview.State.ACCEPTED
        start.assert_called_once()

    @pytest.mark.parametrize("failure_mode", ["dispatch_failed", "timed_out"])
    def test_acceptance_dispatch_failure_or_timeout_reopens_design_from_building(
        self,
        failure_mode,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        from simulate.tasks import environment_source_imports as tasks

        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        revision = _revision(client, workspace, job)

        if failure_mode == "dispatch_failed":
            patch_target = patch.object(
                tasks.accept_environment_source_review,
                "apply_async",
                side_effect=OSError("broker down"),
            )
        else:
            patch_target = patch.object(
                tasks.accept_environment_source_review,
                "apply_async",
                return_value=None,
            )

        with (
            patch_target,
            patch(START),
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = _approve(client, workspace, job, _sources_body(row), revision)
        assert first.status_code == 200, first.content

        if failure_mode == "timed_out":
            budget = timedelta(seconds=tasks.SOURCE_REVIEW_BUDGET_SECONDS)
            stuck = _row(job)
            assert stuck.state == HarnessSourceReview.State.ACCEPTING
            stuck.acceptance["started_at"] = (timezone.now() - budget).isoformat()
            stuck.save(update_fields=["acceptance"])
            reviews.get_review(_request(user, workspace), stuck.id)

        job.refresh_from_db()
        assert (job.state, job.current_stage, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
            AWAITING_APPROVAL,
        )
        assert status_for(job) == "awaiting_approval"
        reopened = _row(job)
        assert reopened.state == HarnessSourceReview.State.READY
        assert reopened.acceptance["error"] == (
            "source_accept_dispatch_failed"
            if failure_mode == "dispatch_failed"
            else "source_acceptance_timed_out"
        )

    def test_reopen_after_sources_refused_defers_contract_removal_to_commit_and_skips_on_rollback(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        from django.db import transaction

        from simulate.services.harness_design_review import (
            reopen_after_sources_refused,
        )
        from simulate.services.harness_designs import AWAITING_REVIEW

        def _make_approved_with_seed():
            job = _sourced_build(user, workspace, documents)
            row = _row(job)
            seed_key = f"environment-contracts/{job.organization_id}/{job.id}/seed.json"
            metadata = dict(job.payload["metadata"])
            metadata["design_review"] = {
                **metadata["design_review"],
                "status": APPROVED,
                "approved_seed_key": seed_key,
            }
            job.payload = {**job.payload, "metadata": metadata}
            job.state = HostedHarnessJob.State.QUEUED
            job.current_stage = AWAITING_REVIEW
            job.save(update_fields=["payload", "state", "current_stage", "updated_at"])
            return job, row, seed_key

        # 1. Commit path: remove_contract must NOT run while inside the open transaction,
        #    and MUST run once the transaction commits.
        job, row, seed_key = _make_approved_with_seed()
        with (
            patch("simulate.services.agent_contracts.remove_contract") as removed,
            patch(
                "simulate.utils.websocket_notifications.notify_environment_update"
            ) as notify,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            with transaction.atomic():
                assert reopen_after_sources_refused(job.id, row.id) is True
                removed.assert_not_called()
                notify.assert_not_called()
        assert len(callbacks) == 2
        notify.assert_called_once()
        assert notify.call_args.kwargs["job_id"] == str(job.id)
        removed.assert_called_once_with(seed_key)

        # 2. Rollback path: if the enclosing transaction rolls back, remove_contract never runs.
        job2, row2, _ = _make_approved_with_seed()
        with (
            patch("simulate.services.agent_contracts.remove_contract") as removed,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            with pytest.raises(RuntimeError, match="abort"), transaction.atomic():
                assert reopen_after_sources_refused(job2.id, row2.id) is True
                removed.assert_not_called()
                raise RuntimeError("abort")
        assert callbacks == []
        removed.assert_not_called()
        job2.refresh_from_db()
        assert job2.state == HostedHarnessJob.State.QUEUED

    def test_fail_acceptance_rolls_back_review_update_if_design_reopen_raises(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
        django_capture_on_commit_callbacks,
    ):
        from simulate.services.harness_designs import AWAITING_REVIEW
        from simulate.tasks import environment_source_imports as tasks

        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        revision = _revision(client, workspace, job)
        with (
            patch.object(
                tasks.accept_environment_source_review,
                "apply_async",
                return_value=None,
            ),
            patch(START),
            django_capture_on_commit_callbacks(execute=True),
        ):
            approved = _approve(client, workspace, job, _sources_body(row), revision)
        assert approved.status_code == 200, approved.content
        accepting = _row(job)
        assert accepting.state == HarnessSourceReview.State.ACCEPTING
        attempt = accepting.acceptance["attempt"]

        with (
            patch(
                "simulate.services.harness_design_review.reopen_after_sources_refused",
                side_effect=RuntimeError("reopen failed"),
            ),
            pytest.raises(RuntimeError, match="reopen failed"),
        ):
            reviews._fail_acceptance(
                accepting.id, attempt, "source_accept_dispatch_failed"
            )

        accepting.refresh_from_db()
        job.refresh_from_db()
        assert accepting.state == HarnessSourceReview.State.ACCEPTING
        assert accepting.acceptance["attempt"] == attempt
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.QUEUED,
            AWAITING_REVIEW,
        )

    def test_serialize_job_and_jobs_list_query_source_review_once(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from simulate.services.harness_provider import (
            HostedHarnessProvider,
            serialize_job,
        )

        # Build 4 waiting sourced jobs across distinct source review states.
        reading_job = _sourced_build(user, workspace, documents)
        HarnessSourceReview.objects.filter(pk=_row(reading_job).pk).update(
            state=HarnessSourceReview.State.READING,
            draft_digest="",
            preview={},
        )
        applying_job = _sourced_build(user, workspace, documents)
        HarnessSourceReview.objects.filter(pk=_row(applying_job).pk).update(
            state=HarnessSourceReview.State.READING,
            draft_digest="sha256:" + "a" * 64,
            preview={"sources": [{"pin": {"source_id": f"src_{documents[0].id.hex}"}}]},
        )
        failed_job = _sourced_build(user, workspace, documents)
        HarnessSourceReview.objects.filter(pk=_row(failed_job).pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR,
            draft_digest="",
            preview={
                "sources": [],
                "diagnostics": [
                    {
                        "code": "source_parse_failed",
                        "severity": "blocking",
                        "span": {"source_id": f"src_{documents[0].id.hex}"},
                    }
                ],
            },
        )
        ready_job = _sourced_build(user, workspace, documents)

        table = HarnessSourceReview._meta.db_table

        def _source_review_queries(ctx) -> list[str]:
            return [q["sql"] for q in ctx.captured_queries if table in q["sql"]]

        # Single serialize_job reads HarnessSourceReview exactly once (no double preview fetch).
        with CaptureQueriesContext(connection) as single_ctx:
            single = serialize_job(applying_job)
        assert len(_source_review_queries(single_ctx)) == 1
        assert single["status"]["stage"] == "applying_sources"
        assert single["job"]["metadata"]["source_review"]["applying"] is True

        # Jobs list preloads all 4 waiting jobs' source reviews in a single batched query.
        req = _request(user, workspace)
        req.query_params = {}
        with CaptureQueriesContext(connection) as list_ctx:
            response = HostedHarnessProvider().list(req)
        assert response.status_code == 200
        assert len(_source_review_queries(list_ctx)) == 1
        by_id = {entry["job"]["job_id"]: entry for entry in response.data}
        assert by_id[str(reading_job.id)]["status"]["stage"] == "reading_sources"
        assert (
            by_id[str(reading_job.id)]["job"]["metadata"]["source_review"]["applying"]
            is False
        )
        assert by_id[str(applying_job.id)]["status"]["stage"] == "applying_sources"
        assert (
            by_id[str(applying_job.id)]["job"]["metadata"]["source_review"]["applying"]
            is True
        )
        assert by_id[str(failed_job.id)]["status"]["stage"] == "source_read_failed"
        assert (
            by_id[str(failed_job.id)]["job"]["metadata"]["source_review"]["failed"]
            is True
        )
        assert by_id[str(ready_job.id)]["status"]["stage"] == AWAITING_STAGE


@pytest.mark.django_db
class TestRemove:
    def test_removing_one_file_reads_the_rest_again(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        first = _row(job)

        response = _post(
            client,
            workspace,
            URL.format(job.id) + "sources/remove/",
            {"key": f"document:{documents[0].id}"},
        )

        assert response.status_code == 200, response.content
        job.refresh_from_db()
        assert job.payload["metadata"]["build_source_selection"]["document_ids"] == [
            str(documents[1].id)
        ]
        second = _row(job)
        assert str(second.id) == response.json()["source_review_id"] != str(first.id)
        assert second.state == HarnessSourceReview.State.READY
        first.refresh_from_db()
        assert first.state == HarnessSourceReview.State.CANCELLED
        assert (job.state, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_APPROVAL,
        )

    def test_removing_every_file_builds_from_the_agent_alone(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        for document in documents:
            response = _post(
                client,
                workspace,
                URL.format(job.id) + "sources/remove/",
                {"key": f"document:{document.id}"},
            )
            assert response.status_code == 200, response.content
        assert response.json()["source_review_id"] is None
        job.refresh_from_db()
        assert "build_source_selection" not in job.payload["metadata"]
        assert "source_review_id" not in job.payload["metadata"]

        with patch(START) as start:
            approved = _approve(client, workspace, job)

        assert approved.status_code == 200, approved.content
        job.refresh_from_db()
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.QUEUED,
            "queued",
        )
        start.assert_called_once()

    def test_try_again_after_the_only_file_was_removed_says_none_are_left(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents[:1])
        first = _row(job)
        HarnessSourceReview.objects.filter(pk=first.pk).update(
            state=HarnessSourceReview.State.NEEDS_REPAIR
        )

        removed = _post(
            client,
            workspace,
            URL.format(job.id) + "sources/remove/",
            {"key": f"document:{documents[0].id}"},
        )
        assert removed.status_code == 200, removed.content
        assert removed.json()["source_review_id"] is None
        first.refresh_from_db()
        assert first.state == HarnessSourceReview.State.CANCELLED

        retried = _post(client, workspace, URL.format(job.id) + "sources/retry/")

        assert retried.status_code == 409, retried.content
        assert retried.json()["error"] == "design_sources_none"
        job.refresh_from_db()
        assert (job.state, job.current_stage, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
            AWAITING_APPROVAL,
        )
        with patch(START) as start:
            approved = _approve(client, workspace, job)
        assert approved.status_code == 200, approved.content
        start.assert_called_once()

    def test_try_again_reads_the_files_left_after_a_remove(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        first = _row(job)

        with patch.object(
            reviews.sources,
            "prepare_draft",
            side_effect=OSError("source processor down"),
        ):
            removed = _post(
                client,
                workspace,
                URL.format(job.id) + "sources/remove/",
                {"key": f"document:{documents[0].id}"},
            )
        assert removed.status_code == 200, removed.content
        job.refresh_from_db()
        second = _row(job)
        assert str(second.id) == removed.json()["source_review_id"] != str(first.id)
        assert second.state == HarnessSourceReview.State.NEEDS_REPAIR

        retried = _post(client, workspace, URL.format(job.id) + "sources/retry/")

        assert retried.status_code == 200, retried.content
        assert retried.json()["source_review_id"] == str(second.id)
        job.refresh_from_db()
        assert _row(job).state == HarnessSourceReview.State.READY
        first.refresh_from_db()
        assert first.state == HarnessSourceReview.State.CANCELLED

        with patch(START):
            approved = _approve(client, workspace, job, _sources_body(_row(job)))
        assert approved.status_code == 200, approved.content
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        pin = job.payload["metadata"]["build_source_pin"]
        assert pin["review_id"] == str(second.id)

    @pytest.mark.parametrize("ended", ["approved", "cancelled"])
    def test_sources_cannot_change_once_the_design_is_closed(
        self,
        ended,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.hosted_harness import request_cancellation

        job = _sourced_build(user, workspace, documents)
        if ended == "approved":
            with patch(START):
                approved = _approve(client, workspace, job, _sources_body(_row(job)))
            assert approved.status_code == 200, approved.content
        else:
            request_cancellation(job, "user_canceled")

        for path, body in (
            ("sources/retry/", None),
            ("sources/remove/", {"key": f"document:{documents[0].id}"}),
        ):
            response = _post(client, workspace, URL.format(job.id) + path, body)
            assert response.status_code == 409, response.content
            assert response.json()["error"] == "design_sources_closed"

    def test_a_source_not_in_the_build_is_not_found(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)

        response = _post(
            client,
            workspace,
            URL.format(job.id) + "sources/remove/",
            {"key": f"document:{uuid.uuid4()}"},
        )

        assert response.status_code == 404, response.content
        assert _row(job).state == HarnessSourceReview.State.READY


@pytest.mark.django_db
class TestCancel:
    def test_discard_ends_the_design_the_sources_and_the_build(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)

        response = _post(client, workspace, URL.format(job.id) + "discard/")

        assert response.status_code == 200, response.content
        job = HostedHarnessJob.all_objects.get(id=job.id)
        assert job.state == HostedHarnessJob.State.CANCELED
        assert stored_review(job)["status"] == "discarded"
        assert _row(job).state == HarnessSourceReview.State.CANCELLED

    def test_cancelling_the_build_closes_its_sources(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        from simulate.services.hosted_harness import request_cancellation

        job = _sourced_build(user, workspace, documents)

        request_cancellation(job, "user_canceled")

        job.refresh_from_db()
        assert stored_review(job)["status"] == "discarded"
        assert _row(job).state == HarnessSourceReview.State.CANCELLED

    @pytest.mark.parametrize(
        ("action", "job_state", "code"),
        [
            ("cancel", HostedHarnessJob.State.CANCELED, "source_review_cancelled"),
            ("expire", HostedHarnessJob.State.FAILED, "source_review_expired"),
        ],
    )
    def test_a_source_review_that_ends_ends_the_waiting_build(
        self,
        action,
        job_state,
        code,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        request = _request(user, workspace)

        if action == "cancel":
            reviews.cancel_review(
                request,
                row.id,
                expected_revision=row.revision,
                expected_draft_digest=row.draft_digest,
            )
        else:
            assert stored_review(job)["status"] == AWAITING_APPROVAL
            HarnessSourceReview.objects.filter(pk=row.pk).update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
            reviews.get_review(request, row.id)

        job.refresh_from_db()
        assert (job.state, job.failure["code"]) == (job_state, code)
        assert stored_review(job)["status"] == "discarded"


def _open_design(job):
    create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)
    job.refresh_from_db()


@pytest.mark.django_db
class TestExpiryWhileTheAgentIsRead:
    def test_sources_past_their_window_wait_while_the_agent_is_read(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents, design=READING)
        row = _row(job)
        HarnessSourceReview.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(minutes=5)
        )

        reviews.get_review(_request(user, workspace), row.id)

        job.refresh_from_db()
        assert (job.state, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            READING,
        )
        assert _row(job).state == HarnessSourceReview.State.READY

        _open_design(job)

        assert _row(job).expires_at > timezone.now() + timedelta(minutes=29)
        with patch(START):
            approved = _approve(client, workspace, job, _sources_body(_row(job)))
        assert approved.status_code == 200, approved.content
        assert _row(job).state == HarnessSourceReview.State.ACCEPTED

    def test_opening_the_design_restarts_the_source_window(
        self,
        client,
        user,
        workspace,
        documents,
        monkeypatch,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents, design=READING)
        row = _row(job)
        first_end = timezone.now() + timedelta(minutes=5)
        HarnessSourceReview.objects.filter(pk=row.pk).update(expires_at=first_end)

        _open_design(job)
        later = first_end + timedelta(minutes=10)
        monkeypatch.setattr(reviews, "timezone", SimpleNamespace(now=lambda: later))

        assert reviews.get_review(_request(user, workspace), row.id)["state"] == (
            HarnessSourceReview.State.READY
        )
        with patch(START):
            approved = _approve(client, workspace, job, _sources_body(_row(job)))
        assert approved.status_code == 200, approved.content
        assert _row(job).state == HarnessSourceReview.State.ACCEPTED

    def test_the_sweep_keeps_the_staging_while_the_agent_is_read(
        self,
        user,
        workspace,
        documents,
        monkeypatch,
        mock_processor,  # noqa: F811
    ):
        from simulate.tasks import environment_source_imports as cleanup

        job = _sourced_build(user, workspace, documents, design=READING)
        row = _row(job)
        HarnessSourceReview.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        removed, rearmed = [], []
        monkeypatch.setattr(cleanup, "remove_private", removed.append)
        monkeypatch.setattr(
            reviews.sources,
            "_schedule_staging_expiry_at",
            lambda key, when: rearmed.append(key),
        )
        key = reviews._staging_key(row)

        assert cleanup.expire_environment_source_import._original_func(key) == {
            "expired": False
        }

        assert removed == []
        assert rearmed == [key]
        assert _row(job).state == HarnessSourceReview.State.READY
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.RECEIVED


@pytest.mark.django_db
class TestSourceScope:
    def test_a_coding_agent_key_cannot_remove_the_last_source(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents[:1])

        # Pre-resolve URLs so lazy view imports bind the real coding_agent_key, not the patch.
        resolve(URL.format(job.id) + "sources/remove/")
        with patch(CODING_AGENT_KEY, return_value=object()):
            response = _post(
                client,
                workspace,
                URL.format(job.id) + "sources/remove/",
                {"key": f"document:{documents[0].id}"},
            )

        assert response.status_code == 404, response.content
        job.refresh_from_db()
        assert job.payload["metadata"]["build_source_selection"]["document_ids"] == [
            str(documents[0].id)
        ]
        assert _row(job).state == HarnessSourceReview.State.READY


@pytest.mark.django_db
class TestAcceptRefused:
    def test_sources_refused_after_approve_put_the_design_back(
        self,
        client,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)

        with (
            patch.object(
                reviews.sources,
                "accept_checkpoint_review",
                side_effect=reviews.HostedHarnessError(
                    "knowledge_base_forbidden", "No access", status_code=403
                ),
            ),
            patch(START) as start,
        ):
            approved = _approve(client, workspace, job, _sources_body(_row(job)))

        assert approved.status_code == 200, approved.content
        start.assert_not_called()
        job.refresh_from_db()
        assert (job.state, job.current_stage, stored_review(job)["status"]) == (
            HostedHarnessJob.State.RECEIVED,
            AWAITING_STAGE,
            AWAITING_APPROVAL,
        )
        refused = _row(job)
        assert refused.state == HarnessSourceReview.State.READY
        assert refused.acceptance["error"] == "knowledge_base_forbidden"

        removed = _post(
            client,
            workspace,
            URL.format(job.id) + "sources/remove/",
            {"key": f"document:{documents[0].id}"},
        )
        assert removed.status_code == 200, removed.content
        refused.refresh_from_db()
        assert refused.state == HarnessSourceReview.State.CANCELLED
        job.refresh_from_db()
        fresh = _row(job)
        assert fresh.id != refused.id
        assert fresh.state == HarnessSourceReview.State.READY


@pytest.mark.django_db
class TestRetryWithSources:
    def _failed_reading(self, user, workspace, documents):
        job = _sourced_build(user, workspace, documents, design=READING)
        first = _row(job)
        assert fail_design_reading(
            str(job.id),
            code="agent_unreadable",
            message="Reading the agent failed.",
            retryable=True,
        )
        job.refresh_from_db()
        first.refresh_from_db()
        assert first.state == HarnessSourceReview.State.CANCELLED
        return job, first

    def test_a_retried_reading_reads_the_same_sources_again(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job, first = self._failed_reading(user, workspace, documents)
        assert retryable(job)

        with patch(AUTHORING), patch(START) as start, patch(SCHEDULE) as schedule:
            retry_failed_build(
                job,
                user=user,
                base_url=BASE_URL,
                request=_request(user, workspace),
            )

        start.assert_not_called()
        schedule.assert_called_once_with(str(job.id))
        job.refresh_from_db()
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            READING_STAGE,
        )
        fresh = _row(job)
        assert fresh.id != first.id
        assert fresh.state == HarnessSourceReview.State.READY

    def test_sources_that_cannot_be_read_again_refuse_the_retry(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job, first = self._failed_reading(user, workspace, documents)

        with (
            patch(AUTHORING),
            patch(SCHEDULE) as schedule,
            patch.object(
                reviews.sources,
                "capture_documents",
                side_effect=reviews.HostedHarnessError(
                    "source_document_missing", "Gone", status_code=404
                ),
            ),
            pytest.raises(reviews.HostedHarnessError) as refused,
        ):
            retry_failed_build(
                job,
                user=user,
                base_url=BASE_URL,
                request=_request(user, workspace),
            )

        assert (refused.value.code, refused.value.status_code) == (
            "build_retry_sources_unreadable",
            409,
        )
        schedule.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert _row(job).id == first.id

    def test_a_build_whose_sources_expired_unaccepted_is_not_retried(
        self,
        user,
        workspace,
        documents,
        mock_processor,  # noqa: F811
    ):
        job = _sourced_build(user, workspace, documents)
        row = _row(job)
        HarnessSourceReview.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        reviews.get_review(_request(user, workspace), row.id)
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert not retryable(job)

        with patch(AUTHORING), pytest.raises(reviews.HostedHarnessError) as refused:
            retry_failed_build(
                job,
                user=user,
                base_url=BASE_URL,
                request=_request(user, workspace),
            )

        assert refused.value.code == "build_retry_sources_unaccepted"
