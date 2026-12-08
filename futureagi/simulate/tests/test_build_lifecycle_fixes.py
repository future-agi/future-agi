import copy
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.agent_contracts import contract_bytes
from simulate.services.harness_build_retry import retry_failed_build, retryable
from simulate.services.harness_design_review import (
    APPROVED,
    AWAITING_APPROVAL,
    DISCARD_REASON,
    DISCARDED,
    READING,
    READING_FAILED,
    READING_STAGE,
    READING_TIMED_OUT,
    REVIEW_KEY,
    add_edit,
    approve,
    approved_contract_key,
    approved_seed_key,
    fail_design_reading,
    fail_stale_reading,
    open_review_after_reading,
    review_revision,
    stored_review,
    sweep_stale_readings,
)
from simulate.services.harness_design_review_sources import source_items
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _seed_contract_for,
)
from simulate.tasks.harness_agent_versions import (
    DESIGN_READING_DEADLINE_SECONDS,
    read_agent_for_design_review,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_harness_agent_creation import _body as _create_body
from simulate.tests.test_harness_agent_creation import _job as _created
from simulate.tests.test_harness_agent_creation import _post as _create
from simulate.tests.test_harness_agent_creation import gates  # noqa: F401
from simulate.tests.test_harness_design_review import (  # noqa: F401
    APPROVED_KEY,
    CONTRACT,
    URL,
    stored_contracts,
    waiting,
)
from simulate.tests.test_harness_design_review_reading import (  # noqa: F401
    SCHEDULE,
    SIDE_ROW,
    STORED,
    _reading,
    _runtime,
    client,
    review_on,
)
from simulate.tests.test_harness_provider import _v1_payload
from simulate.tests.test_hosted_harness_gateway import _Daytona, _Stopped

GATEWAY = "simulate.services.hosted_harness_gateway"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
AUTHORING = "simulate.services.harness_usage.require_harness_authoring"
READ = "simulate.services.agent_reading_sandbox.read_version_contract"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"
ORG_ID = uuid.uuid4()
ENV_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()
READ_KEY = f"agent-contracts/{ORG_ID}/{uuid.uuid4()}/{VERSION_ID}/read.json"
EDITED_KEY = f"environment-contracts/{ORG_ID}/{ENV_ID}/approved.json"
BASE_URL = "https://platform.example.com"

run_reading = read_agent_for_design_review._original_func


@pytest.fixture
def keep_connection():
    with patch("simulate.tasks.harness_agent_versions.close_old_connections"):
        yield


def _failed_reading(user, workspace, capture, *, can_retry):
    job = _reading(user, workspace, _runtime(), capture)
    assert fail_design_reading(
        str(job.id),
        code="agent_unreadable",
        message="Reading the agent failed.",
        retryable=can_retry,
    )
    job.refresh_from_db()
    return job


def _age_reading(job, seconds):
    review = stored_review(job)
    review["created_at"] = (timezone.now() - timedelta(seconds=seconds)).isoformat()
    job.payload["metadata"][REVIEW_KEY] = review
    job.save(update_fields=["payload", "updated_at"])


def _approved_job(**review):
    return SimpleNamespace(
        id=ENV_ID,
        organization_id=ORG_ID,
        payload={
            "metadata": {
                REVIEW_KEY: {
                    "status": APPROVED,
                    "agent_version_id": str(VERSION_ID),
                    "approved_contract_key": "",
                    "source_contract_key": READ_KEY,
                    **review,
                }
            }
        },
        agent_version_id=VERSION_ID,
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("review_on")
class TestRetryAfterAFailedReading:
    def test_a_reading_that_failed_for_good_is_not_tried_again(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _failed_reading(
            user, workspace, django_capture_on_commit_callbacks, can_retry=False
        )

        with (
            patch(AUTHORING),
            patch(START) as start,
            patch(SCHEDULE) as schedule,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert (refused.value.code, refused.value.status_code) == (
            "build_retry_not_retryable",
            409,
        )
        start.assert_not_called()
        schedule.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert not retryable(job)

    def test_a_reading_that_cannot_start_again_leaves_the_build_failed(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _failed_reading(
            user, workspace, django_capture_on_commit_callbacks, can_retry=True
        )

        with (
            patch(AUTHORING),
            patch(START) as start,
            patch(SCHEDULE, side_effect=RuntimeError("temporal down")),
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert refused.value.code == "scheduler_unavailable"
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == "agent_unreadable"
        assert stored_review(job)["status"] == READING_FAILED

    def test_a_failed_reading_is_read_again_and_never_built_unapproved(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _failed_reading(
            user, workspace, django_capture_on_commit_callbacks, can_retry=True
        )
        assert retryable(job)

        with patch(AUTHORING), patch(START) as start, patch(SCHEDULE) as schedule:
            retried, point = retry_failed_build(job, user=user, base_url=BASE_URL)

        assert point == "start"
        start.assert_not_called()
        schedule.assert_called_once_with(str(job.id))
        job.refresh_from_db()
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.RECEIVED,
            READING_STAGE,
        )
        assert (job.failure, job.terminal_at) == (None, None)
        assert stored_review(job)["status"] == READING
        assert retried.state == HostedHarnessJob.State.RECEIVED

    def test_a_reading_stuck_past_its_deadline_can_be_tried_again(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)
        _age_reading(job, DESIGN_READING_DEADLINE_SECONDS + 60)

        with patch(AUTHORING), patch(START) as start, patch(SCHEDULE) as schedule:
            retry_failed_build(job, user=user, base_url=BASE_URL)

        start.assert_not_called()
        schedule.assert_called_once_with(str(job.id))
        job.refresh_from_db()
        assert stored_review(job)["status"] == READING


@pytest.mark.django_db
class TestApproveRollback:
    def test_a_build_that_started_before_its_start_failed_keeps_its_design(
        self,
        user,
        waiting,  # noqa: F811
        stored_contracts,  # noqa: F811
    ):
        edited = add_edit(
            waiting, op="remove", kind="tool", item_id="notify", text=None, user=user
        )

        def started_then_lost(*_args, **_kwargs):
            HostedHarnessJob.no_workspace_objects.filter(id=waiting.id).update(
                state=HostedHarnessJob.State.RUNNING
            )
            raise RuntimeError("response lost")

        with (
            patch(START, side_effect=started_then_lost),
            patch("simulate.services.agent_contracts.remove_contract") as removed,
            pytest.raises(HostedHarnessError),
        ):
            approve(
                edited,
                user=user,
                base_url=BASE_URL,
                revision=review_revision(stored_review(edited)),
            )

        removed.assert_not_called()
        waiting.refresh_from_db()
        assert waiting.state == HostedHarnessJob.State.RUNNING
        review = stored_review(waiting)
        assert review["status"] == APPROVED
        assert review["approved_contract_key"] == APPROVED_KEY


class TestApprovedSeed:
    @pytest.fixture(autouse=True)
    def seeding_on(self, settings):
        settings.HARNESS_SEED_CONTRACT_ENABLED = True

    def test_an_edited_design_that_cannot_be_read_fails_the_build(self):
        job = _approved_job(approved_contract_key=EDITED_KEY)

        with (
            patch("simulate.services.agent_contracts.read_contract", return_value=None),
            patch(STORED, return_value=copy.deepcopy(CONTRACT)),
            pytest.raises(HostedHarnessError) as failed,
        ):
            _seed_contract_for(job)

        assert (failed.value.code, failed.value.retryable) == (
            "approved_design_unreadable",
            True,
        )

    def test_an_unchanged_design_whose_reading_is_gone_fails_the_build(self):
        job = _approved_job()

        with (
            patch("simulate.services.agent_contracts.read_contract", return_value=None),
            patch(STORED, return_value=copy.deepcopy(CONTRACT)),
            pytest.raises(HostedHarnessError) as failed,
        ):
            _seed_contract_for(job)

        assert failed.value.code == "approved_design_unreadable"

    def test_an_unchanged_design_seeds_from_the_contract_it_was_read_from(self):
        reviewed = {**copy.deepcopy(CONTRACT), "reading_inputs": {}}
        replaced = {"agent": {"name": "a later build"}}
        job = _approved_job()

        with (
            patch(
                "simulate.services.agent_contracts.read_contract",
                side_effect=lambda key: reviewed if key == READ_KEY else None,
            ),
            patch(STORED, return_value=replaced),
        ):
            body = _seed_contract_for(job)

        assert body == contract_bytes(reviewed)

    def test_an_edited_design_seeds_from_its_stored_edit(self):
        edited = {"agent": {"name": "edited"}}
        job = _approved_job(approved_contract_key=EDITED_KEY)

        with patch(
            "simulate.services.agent_contracts.read_contract",
            side_effect=lambda key: edited if key == EDITED_KEY else None,
        ):
            assert _seed_contract_for(job) == contract_bytes(edited)

    def test_a_design_approved_before_seeding_was_switched_off_fails_the_build(
        self, settings
    ):
        settings.HARNESS_SEED_CONTRACT_ENABLED = False
        job = _approved_job(approved_contract_key=EDITED_KEY)

        with pytest.raises(HostedHarnessError) as failed:
            _seed_contract_for(job)

        assert (failed.value.code, failed.value.retryable) == (
            "approved_design_not_used",
            True,
        )


class TestStoredReviewKeys:
    @pytest.fixture(autouse=True)
    def seeding_on(self, settings):
        settings.HARNESS_SEED_CONTRACT_ENABLED = True

    @pytest.mark.parametrize(
        "review",
        [
            {
                "approved_contract_key": (
                    f"environment-contracts/{ORG_ID}/{uuid.uuid4()}/approved.json"
                )
            },
            {
                "approved_seed_key": (
                    f"environment-contracts/{uuid.uuid4()}/{ENV_ID}/approved.json"
                )
            },
            {"approved_seed_key": "uploads/another-org/secret.json"},
            {
                "approved_seed_key": (
                    f"environment-contracts/{ORG_ID}/{ENV_ID}/../../x/approved.json"
                )
            },
            {
                "source_contract_key": (
                    f"agent-contracts/{uuid.uuid4()}/agent/{VERSION_ID}/read.json"
                )
            },
            {
                "source_contract_key": (
                    f"agent-contracts/{ORG_ID}/agent/{uuid.uuid4()}/read.json"
                )
            },
        ],
    )
    def test_a_key_outside_the_environment_is_never_read(self, review):
        job = _approved_job(**review)

        with (
            patch("simulate.services.agent_contracts.read_contract") as read,
            patch(STORED, return_value=None),
        ):
            assert _seed_contract_for(job) is None

        read.assert_not_called()
        assert approved_seed_key(job) == ""
        assert approved_contract_key(job) == ""

    def test_the_environments_own_keys_are_read(self):
        job = _approved_job(approved_contract_key=EDITED_KEY)

        assert approved_contract_key(job) == EDITED_KEY
        assert approved_seed_key(job) == EDITED_KEY
        assert approved_seed_key(_approved_job()) == READ_KEY


@pytest.mark.django_db
def test_a_client_cannot_send_its_own_design_review(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    settings,
):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PROVIDER = "hosted"
    review = {
        "status": APPROVED,
        "approved_contract_key": "environment-contracts/other/env/approved.json",
        "approved_seed_key": "environment-contracts/other/env/approved.json",
    }

    response = _create(
        client, workspace, _create_body(metadata={"name": "x", REVIEW_KEY: review})
    )

    assert response.status_code == 400
    assert b"metadata contains reserved execution-control keys" in response.content
    assert not HostedHarnessJob.no_workspace_objects.filter(
        workspace=workspace
    ).exists()
    gates.start.assert_not_called()


def _workspace_beside(user, workspace):
    return Workspace.objects.create(
        name="Other",
        organization=workspace.organization,
        is_active=True,
        created_by=user,
    )


def _knowledge_base_build(user, workspace, kb):
    payload = _v1_payload(scenario_count=3)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "build_source_selection": {
            "document_ids": [],
            "document_purposes": {},
            "knowledge_base": [{"kb_id": str(kb.id), "file_ids": []}],
        },
    }
    job, _ = create_hosted_job(
        user.organization,
        payload,
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.RECEIVED,
    )
    return job


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("where", "named"),
    [
        ("own", "Payroll handbook"),
        ("none", "Payroll handbook"),
        ("another workspace", "Knowledge Base"),
    ],
)
def test_review_sources_name_only_knowledge_bases_of_the_environments_workspace(
    user, workspace, where, named
):
    kb_workspace = workspace if where == "own" else None
    if where == "another workspace":
        kb_workspace = _workspace_beside(user, workspace)
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Payroll handbook",
        organization=user.organization,
        workspace=kb_workspace,
        status=StatusType.COMPLETED.value,
    )

    items = source_items(_knowledge_base_build(user, workspace, kb))

    assert items == [{"key": f"kb:{kb.id}", "kind": "knowledge_base", "name": named}]


@pytest.mark.django_db
def test_a_build_that_did_not_use_its_approved_design_fails(organization, monkeypatch):
    from simulate.services.hosted_harness import record_cleanup

    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key="design-ignored")
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda attempt, *, retry_pending=False: record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=retry_pending,
            details={"provider": "test"},
        ),
    )
    with patch(
        f"{GATEWAY}.HostedSourceAcquirer.acquire", return_value=(b"archive", "")
    ):
        attempt = gateway.launch(job, endpoint_base_url=BASE_URL)
    job.refresh_from_db()
    job.payload = {
        **job.payload,
        "metadata": {
            **(job.payload.get("metadata") or {}),
            "seeded_contract": True,
            REVIEW_KEY: {
                "status": APPROVED,
                "approved_contract_key": (
                    f"environment-contracts/{organization.id}/{job.id}/approved.json"
                ),
            },
        },
    }
    job.save(update_fields=["payload"])
    authored = json.dumps({"agent": {"name": "the live agent"}}).encode()

    def download(path, _timeout):
        if path == "/work/authoring/contract.json":
            return authored
        raise FileNotFoundError(path)

    sandbox = SimpleNamespace(fs=SimpleNamespace(download_file=download))

    def inspect(current):
        HostedHarnessGateway._sync_authoring_progress(current, sandbox)
        return {"exit_code": None, "logs": ""}

    monkeypatch.setattr(gateway, "inspect", inspect)

    job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "approved_design_not_used"
    assert job.state == HostedHarnessJob.State.FAILED
    assert (job.failure["code"], job.failure["retryable"]) == (
        "approved_design_not_used",
        True,
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("review_on")
class TestOpenReviewAfterReading:
    def test_a_reading_that_left_no_record_fails_instead_of_opening(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        runtime = _runtime()
        job = _reading(user, workspace, runtime, django_capture_on_commit_callbacks)

        with (
            patch(SIDE_ROW, return_value=runtime),
            patch(STORED, return_value=copy.deepcopy(CONTRACT)),
        ):
            opened = open_review_after_reading(str(job.id))

        assert opened == "failed"
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == "agent_design_missing"
        assert stored_review(job)["status"] == READING_FAILED


@pytest.mark.django_db
@pytest.mark.usefixtures("review_on")
class TestReadingThatDies:
    def test_the_last_attempt_keeps_the_readings_message_and_retry_rule(
        self,
        user,
        workspace,
        keep_connection,
        django_capture_on_commit_callbacks,
    ):
        runtime = _runtime()
        job = _reading(user, workspace, runtime, django_capture_on_commit_callbacks)
        refusal = HostedHarnessError(
            "repository_unreachable", "The repository is gone.", retryable=False
        )

        with (
            patch(READ, side_effect=refusal),
            patch(ACTIVITY_INFO, return_value=None),
            patch(SIDE_ROW, return_value=runtime),
            patch(STORED, return_value=None),
            patch("simulate.tasks.harness_agent_versions.logger") as logger,
        ):
            outcome = run_reading(str(job.id))

        assert outcome == "failed"
        job.refresh_from_db()
        assert job.failure["code"] == "repository_unreachable"
        assert job.failure["message"] == "The repository is gone."
        assert job.failure["retryable"] is False
        assert logger.warning.call_args.kwargs["exc_info"] is True

    def test_a_reading_that_cannot_be_retried_is_closed_on_its_first_attempt(
        self,
        user,
        workspace,
        keep_connection,
        django_capture_on_commit_callbacks,
    ):
        runtime = _runtime()
        job = _reading(user, workspace, runtime, django_capture_on_commit_callbacks)
        refusal = HostedHarnessError(
            "repository_unreachable", "The repository is gone.", retryable=False
        )

        with (
            patch(READ, side_effect=refusal),
            patch(
                ACTIVITY_INFO,
                return_value=SimpleNamespace(attempt=1, workflow_run_id="run-1"),
            ),
            patch(SIDE_ROW, return_value=runtime),
            patch(STORED, return_value=None),
        ):
            outcome = run_reading(str(job.id))

        assert outcome == "failed"
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED

    def test_a_crash_with_retries_left_is_retried(
        self,
        user,
        workspace,
        keep_connection,
        django_capture_on_commit_callbacks,
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)

        with (
            patch(READ, side_effect=RuntimeError("sandbox died")),
            patch(
                ACTIVITY_INFO,
                return_value=SimpleNamespace(attempt=1, workflow_run_id="run-1"),
            ),
            pytest.raises(RuntimeError),
        ):
            run_reading(str(job.id))

        job.refresh_from_db()
        assert stored_review(job)["status"] == READING

    def test_the_sweep_fails_a_reading_past_its_deadline(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)
        _age_reading(job, DESIGN_READING_DEADLINE_SECONDS + 60)

        assert sweep_stale_readings() == {"checked": 1, "failed": 1}

        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.failure["code"] == READING_TIMED_OUT
        assert job.failure["retryable"] is True
        assert stored_review(job)["status"] == READING_FAILED

    def test_the_sweep_leaves_a_fresh_reading_alone(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)
        _age_reading(job, DESIGN_READING_DEADLINE_SECONDS - 60)

        assert sweep_stale_readings() == {"checked": 1, "failed": 0}

        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.RECEIVED
        assert stored_review(job)["status"] == READING

    def test_one_failing_reading_does_not_stop_the_sweep(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)
        _age_reading(job, DESIGN_READING_DEADLINE_SECONDS + 60)

        with patch(
            "simulate.services.harness_design_review.fail_stale_reading",
            side_effect=RuntimeError("boom"),
        ):
            assert sweep_stale_readings() == {"checked": 1, "failed": 0}

        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.RECEIVED

    def test_reading_the_design_page_leaves_a_stale_reading_unchanged(
        self,
        client,  # noqa: F811
        user,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)
        _age_reading(job, DESIGN_READING_DEADLINE_SECONDS + 60)

        client.get(URL.format(job.id), HTTP_X_WORKSPACE_ID=str(workspace.id))

        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.RECEIVED
        assert stored_review(job)["status"] == READING

    def test_the_sweep_runs_every_five_minutes_as_a_registered_activity(self):
        from simulate.tasks.harness_agent_versions import sweep_stale_design_readings
        from tfc.temporal.common import registry
        from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
        from tfc.temporal.schedules import ALL_SCHEDULES

        (config,) = [
            schedule
            for schedule in ALL_SCHEDULES
            if schedule.schedule_id == "sweep-stale-design-readings"
        ]
        assert (config.activity_name, config.interval_seconds, config.queue) == (
            sweep_stale_design_readings._activity_name,
            300,
            "default",
        )
        assert sweep_stale_design_readings._metadata["max_retries"] == 0
        activities = registry.get_activities_for_queue("default")
        assert _ACTIVITY_WRAPPERS["sweep_stale_design_readings"] in activities

    def test_a_reading_still_in_time_keeps_reading(
        self, user, workspace, django_capture_on_commit_callbacks
    ):
        job = _reading(user, workspace, _runtime(), django_capture_on_commit_callbacks)
        _age_reading(job, DESIGN_READING_DEADLINE_SECONDS - 60)

        assert not fail_stale_reading(job)
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.RECEIVED

    def test_a_build_can_be_discarded_while_its_agent_is_read(
        self,
        client,  # noqa: F811
        user,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        runtime = _runtime()
        job = _reading(user, workspace, runtime, django_capture_on_commit_callbacks)

        response = client.post(
            URL.format(job.id) + "discard/",
            {},
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 200, response.content
        job.refresh_from_db()
        assert (job.state, job.deleted, job.cancel_reason) == (
            HostedHarnessJob.State.CANCELED,
            True,
            DISCARD_REASON,
        )
        with (
            patch(SIDE_ROW, return_value=runtime),
            patch(
                STORED, return_value={**copy.deepcopy(CONTRACT), "reading_inputs": {}}
            ),
        ):
            assert open_review_after_reading(str(job.id)) == "closed"


def _launch_until_capacity(organization, monkeypatch, key, *, seed_profile):
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    material = MagicMock(return_value=({"VAPI_API_KEY": "vapi-key"}, "vapi"))

    def stop(*_args, **_kwargs):
        raise _Stopped

    monkeypatch.setattr(f"{GATEWAY}._seed_contract_for", lambda _job: b"{}")
    monkeypatch.setattr(f"{GATEWAY}._seed_profile_for", lambda _job: seed_profile)
    monkeypatch.setattr(f"{GATEWAY}._provider_import_authoring_material", material)
    monkeypatch.setattr(
        f"{GATEWAY}.PlatformSecretResolver.resolve", lambda _self, _job: {}
    )
    monkeypatch.setattr(
        "simulate.services.harness_agent_versions.stamp_built_commit",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("simulate.services.harness_capacity.configured_capacity", stop)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    with (
        patch(f"{GATEWAY}.HostedSourceAcquirer.acquire", return_value=(b"archive", "")),
        pytest.raises(_Stopped),
    ):
        gateway.launch(job, endpoint_base_url=BASE_URL)
    return material


@pytest.mark.django_db
class TestSeededProviderKey:
    @pytest.fixture(autouse=True)
    def builder_session(self, settings, monkeypatch):
        settings.ALK_HOSTED_BUILDER_SESSION = True
        monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
        monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")

    def test_a_build_handed_the_providers_profile_gets_no_provider_key(
        self, organization, monkeypatch
    ):
        material = _launch_until_capacity(
            organization, monkeypatch, "seeded-profile", seed_profile=b"{}\n"
        )

        material.assert_not_called()

    def test_a_build_without_a_stored_profile_still_gets_the_key_to_fetch_one(
        self, organization, monkeypatch
    ):
        material = _launch_until_capacity(
            organization, monkeypatch, "unseeded-profile", seed_profile=None
        )

        material.assert_called_once()


TARGET_SECRETS_PATH = "/run/futureagi/authoring-target-secrets.json"


def _staged(releases, kind):
    if kind == "release":
        return releases.ReleaseLaunch(
            uploads=(),
            prepare_command="true",
            bundle_command="true",
            simulator={"llm": {"provider": "vertex", "model": "m"}},
            runtime={
                "image_name": _Daytona.runtime_name,
                "image_digest": _Daytona.runtime_digest,
            },
        )
    return releases.AdaptationLaunch(uploads=(), prepare_command="true", command="true")


@pytest.mark.django_db
class TestTargetSecretsRecipient:
    """Only a build that authors from scratch, with no profile to start from, is handed
    the target's own provider key in its control process."""

    @pytest.fixture
    def launch(self, organization, monkeypatch, settings):
        from simulate.services import harness_releases as releases

        settings.ALK_HOSTED_BUILDER_SESSION = True
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = True
        monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
        monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")

        def run(source):
            payload = hosted_job_payload()
            payload["source"] = {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            }
            job, _ = create_hosted_job(
                organization, payload, idempotency_key=f"target-secrets-{source}"
            )
            handed = {
                f"{GATEWAY}._authoring_archive_for": (
                    b"archive" if source == "archive" else None
                ),
                f"{GATEWAY}._seed_profile_for": (
                    b"{}\n" if source == "seed profile" else None
                ),
                f"{GATEWAY}._seed_contract_for": b"{}",
                f"{GATEWAY}._extend_command_for": None,
                f"{GATEWAY}._platform_simulator_material": {},
                f"{GATEWAY}._ask_harness_to_build": None,
                f"{GATEWAY}._ask_harness_to_adapt": None,
                f"{GATEWAY}.HostedSourceAcquirer.acquire": (b"source", ""),
                f"{GATEWAY}.PlatformSecretResolver.resolve": {},
                "simulate.services.harness_agent_versions.stamp_built_commit": None,
            }
            for name, value in handed.items():
                monkeypatch.setattr(name, lambda *_a, _value=value, **_k: _value)
            for kind in ("release", "adaptation"):
                launched = _staged(releases, kind) if source == kind else None
                monkeypatch.setattr(
                    releases,
                    f"{kind}_launch_for",
                    lambda _job, _launched=launched: _launched,
                )
            monkeypatch.setattr(
                f"{GATEWAY}.resolve_authored_connector",
                lambda payload, _archive: payload,
            )
            material = MagicMock(return_value=({"VAPI_API_KEY": "vapi-key"}, "vapi"))
            monkeypatch.setattr(
                f"{GATEWAY}._provider_import_authoring_material", material
            )
            gateway = object.__new__(HostedHarnessGateway)
            gateway.client = _Daytona()
            gateway.snapshot = "alk-hosted-v1"
            gateway.snapshot_digest = ""
            attempt = gateway.launch(job, endpoint_base_url=BASE_URL)
            assert attempt.state == HostedHarnessAttempt.State.RUNNING
            return material, gateway.client.sandbox

        return run

    @pytest.mark.parametrize(
        "source", ["archive", "release", "adaptation", "seed profile"]
    )
    def test_a_job_handed_what_it_would_author_gets_no_target_secrets(
        self, launch, source
    ):
        material, sandbox = launch(source)

        material.assert_not_called()
        assert TARGET_SECRETS_PATH not in sandbox.fs.uploads
        assert not [
            path for path, body in sandbox.fs.uploads.items() if b"vapi-key" in body
        ]

    def test_a_job_handed_nothing_gets_the_target_secrets(self, launch):
        material, sandbox = launch("nothing")

        material.assert_called_once()
        assert json.loads(sandbox.fs.uploads[TARGET_SECRETS_PATH]) == {
            "VAPI_API_KEY": "vapi-key"
        }


def _canceled(user, workspace, *, reason=USER_CANCELED, review=None):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=3),
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.CANCELED,
    )
    now = timezone.now()
    job.current_stage = HostedHarnessJob.State.CANCELED
    job.cancel_requested_at = now
    job.cancel_reason = reason
    job.terminal_at = now
    if review is not None:
        job.payload["metadata"][REVIEW_KEY] = {"status": review}
    job.save()
    return job


@pytest.mark.django_db
class TestRetryACanceledBuild:
    @pytest.mark.parametrize("review", [None, APPROVED])
    def test_a_build_the_user_stopped_starts_again_from_its_design(
        self, user, workspace, review
    ):
        job = _canceled(user, workspace, review=review)
        assert retryable(job)

        with patch(AUTHORING), patch(START) as start:
            retried, point = retry_failed_build(job, user=user, base_url=BASE_URL)

        assert point == "start"
        start.assert_called_once()
        job.refresh_from_db()
        assert (job.state, job.current_stage) == (
            HostedHarnessJob.State.QUEUED,
            "queued",
        )
        assert (job.cancel_requested_at, job.cancel_reason, job.terminal_at) == (
            None,
            None,
            None,
        )
        assert retried.state == HostedHarnessJob.State.QUEUED

    def test_a_retry_that_cannot_start_leaves_the_build_stopped_by_the_user(
        self, user, workspace
    ):
        job = _canceled(user, workspace, review=APPROVED)
        stopped_at = job.terminal_at

        with (
            patch(AUTHORING),
            patch(START, side_effect=RuntimeError("temporal down")),
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert refused.value.code == "scheduler_unavailable"
        job.refresh_from_db()
        assert (job.state, job.current_stage, job.cancel_reason) == (
            HostedHarnessJob.State.CANCELED,
            HostedHarnessJob.State.CANCELED,
            USER_CANCELED,
        )
        assert job.terminal_at == stopped_at
        assert job.cancel_requested_at is not None
        assert retryable(job)

    @pytest.mark.parametrize(
        ("reason", "review"),
        [
            ("design_discarded", "discarded"),
            ("environment_deleted", APPROVED),
            ("ttl_exceeded", APPROVED),
            (USER_CANCELED, "discarded"),
        ],
    )
    def test_a_build_stopped_any_other_way_is_not_tried_again(
        self, user, workspace, reason, review
    ):
        job = _canceled(user, workspace, reason=reason, review=review)
        assert not retryable(job)

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert (refused.value.code, refused.value.status_code) == (
            "build_retry_not_failed",
            409,
        )
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CANCELED


def _failed_build(user, workspace, review):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=3),
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.FAILED,
    )
    job.current_stage = "failed"
    job.terminal_at = timezone.now()
    job.failure = {"domain": "infrastructure", "code": "sandbox_lost"}
    if review is not None:
        job.payload["metadata"][REVIEW_KEY] = {"status": review}
    job.save()
    return job


def _retry(api, workspace, job):
    return api.post(
        f"/simulate/api/harness-environments/{job.id}/build/retry/",
        {},
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


@pytest.mark.django_db
class TestRetryAnUnapprovedDesign:
    @pytest.fixture(autouse=True)
    def public_base_url(self, settings):
        settings.HARNESS_PUBLIC_BASE_URL = BASE_URL

    @pytest.mark.parametrize("review", [AWAITING_APPROVAL, READING, DISCARDED])
    def test_a_failed_build_whose_design_was_never_approved_is_not_retried(
        self, user, workspace, review
    ):
        job = _failed_build(user, workspace, review)
        assert not retryable(job)

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert (refused.value.code, refused.value.status_code) == (
            "build_retry_design_not_approved",
            409,
        )
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED

    def test_the_retry_endpoint_refuses_an_unapproved_design(
        self,
        client,  # noqa: F811
        user,
        workspace,
    ):
        job = _failed_build(user, workspace, AWAITING_APPROVAL)

        with patch(AUTHORING), patch(START) as start:
            response = _retry(client, workspace, job)

        assert response.status_code == 409, response.content
        assert b"build_retry_design_not_approved" in response.content
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED

    @pytest.mark.parametrize("review", [None, APPROVED])
    def test_the_retry_endpoint_starts_an_approved_build_again(
        self,
        client,  # noqa: F811
        user,
        workspace,
        review,
    ):
        job = _failed_build(user, workspace, review)

        with patch(AUTHORING), patch(START) as start:
            response = _retry(client, workspace, job)

        assert response.status_code == 202, response.content
        assert response.json()["resume_from"] == "start"
        start.assert_called_once()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED


def _fail_the_reading(job):
    assert fail_design_reading(
        str(job.id),
        code="agent_unreadable",
        message="Reading the agent failed.",
        retryable=True,
    )


def _discard_the_review(job):
    job.payload["metadata"][REVIEW_KEY]["status"] = DISCARDED
    job.save(update_fields=["payload"])


@pytest.mark.django_db
class TestReplayAwaitingDesign:
    @pytest.mark.parametrize("change", [None, _fail_the_reading, _discard_the_review])
    def test_a_replayed_create_never_starts_a_build_awaiting_its_design(
        self,
        client,  # noqa: F811
        workspace,
        gates,  # noqa: F811
        review_on,  # noqa: F811
        django_capture_on_commit_callbacks,
        change,
    ):
        review_on.HARNESS_VERSIONING_ENABLED = True
        review_on.HARNESS_PROVIDER = "hosted"
        key = uuid.uuid4().hex
        with (
            patch(STORED, return_value=None),
            patch(SCHEDULE),
            django_capture_on_commit_callbacks(execute=True),
        ):
            job = _created(_create(client, workspace, _create_body(), key=key))
        assert stored_review(job)["status"] == READING
        if change is not None:
            change(job)
        job.refresh_from_db()
        state = job.state

        with patch(STORED, return_value=None), patch(SCHEDULE) as schedule:
            replayed = _create(client, workspace, _create_body(), key=key)

        assert replayed.status_code == 202, replayed.content
        assert replayed.json()["job"]["job_id"] == str(job.id)
        gates.start.assert_not_called()
        schedule.assert_not_called()
        job.refresh_from_db()
        assert job.state == state


def _livekit_build(user, workspace, config, *, version=None):
    job = _failed_build(user, workspace, None)
    job.payload["agent"] = {
        "connector": "livekit",
        "mode": "connect_only",
        "config": config,
        "secret_refs": {},
    }
    job.agent_version = version
    job.save(update_fields=["payload", "agent_version"])
    return job


def _pinned_livekit_version(user, workspace, description):
    from simulate.models import AgentDefinition

    definition = AgentDefinition.objects.create(
        agent_name="Front desk",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        inbound=True,
        organization=user.organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description=description, commit_message="v1", status="active"
    )
    version.configuration_snapshot = {
        **(version.configuration_snapshot or {}),
        "livekit_agent_name": "front-desk",
    }
    version.save(update_fields=["configuration_snapshot"])
    return version


@pytest.mark.django_db
class TestRetryChecksTheStoredAgent:
    @pytest.mark.parametrize(
        ("config", "code"),
        [
            ({"agent_name": "front-desk"}, "agent_prompt_missing"),
            ({"target_system_prompt": "Greet callers."}, "livekit_agent_name_missing"),
        ],
    )
    def test_a_stored_agent_missing_a_field_is_refused_before_it_is_queued(
        self, user, workspace, config, code
    ):
        job = _livekit_build(user, workspace, config)

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert (refused.value.code, refused.value.status_code) == (code, 400)
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.payload["agent"]["config"] == config

    def test_a_pinned_version_missing_its_prompt_is_named(self, user, workspace):
        version = _pinned_livekit_version(user, workspace, "")
        job = _livekit_build(user, workspace, {}, version=version)

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert refused.value.code == "agent_prompt_missing"
        assert refused.value.message.startswith("Version v1 has no prompt")
        assert refused.value.details["agent_version_id"] == str(version.id)
        start.assert_not_called()

    def test_a_stored_agent_is_completed_from_its_pinned_version(self, user, workspace):
        version = _pinned_livekit_version(user, workspace, "Greet callers.")
        job = _livekit_build(user, workspace, {}, version=version)

        with patch(AUTHORING), patch(START) as start:
            retry_failed_build(job, user=user, base_url=BASE_URL)

        start.assert_called_once()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert job.payload["agent"]["config"] == {
            "agent_name": "front-desk",
            "target_system_prompt": "Greet callers.",
        }

    def test_a_stored_agent_with_no_mode_is_checked_as_its_connected_version_reads(
        self, user, workspace
    ):
        # A block stored before builds wrote the mode, for a version connected on
        # the Agents page: a new build of the version checks it, and so does a retry.
        from simulate.models import HarnessAgentVersionRuntime

        version = _pinned_livekit_version(user, workspace, "")
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=version.agent_definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "c" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            agent_payload={"definition_owner": "connected", "config": {}},
        )
        job = _livekit_build(user, workspace, {}, version=version)
        job.payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
        job.save(update_fields=["payload"])

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert refused.value.code == "agent_prompt_missing"
        assert refused.value.message.startswith("Version v1 has no prompt")
        assert refused.value.details["agent_version_id"] == str(version.id)
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED

    @pytest.mark.parametrize(
        ("row", "refused"),
        [
            # Switched to LiveKit from another provider: the old assistant_id
            # is that provider's, never a dispatch name.
            (None, True),
            ({"provider_type": "vapi", "assistant_id": "asst-old"}, True),
            # Saved before dispatch names had their own field.
            ({"provider_type": "livekit", "agent_name": ""}, False),
        ],
        ids=["no-row", "vapi-row", "livekit-row"],
    )
    def test_a_pinned_assistant_id_is_a_dispatch_name_only_beside_a_livekit_row(
        self, user, workspace, row, refused
    ):
        from simulate.models import AgentVersion, ProviderCredentials

        version = _pinned_livekit_version(user, workspace, "Greet callers.")
        AgentVersion.no_workspace_objects.filter(id=version.id).update(
            configuration_snapshot={
                **version.configuration_snapshot,
                "livekit_agent_name": "",
                "assistant_id": "asst-old",
            }
        )
        version.refresh_from_db()
        if row is not None:
            ProviderCredentials.objects.create(agent_version=version, **row)
        job = _livekit_build(
            user,
            workspace,
            {"target_system_prompt": "Greet callers."},
            version=version,
        )

        with patch(AUTHORING), patch(START) as start:
            if refused:
                with pytest.raises(HostedHarnessError) as failure:
                    retry_failed_build(job, user=user, base_url=BASE_URL)
                assert failure.value.code == "livekit_agent_name_missing"
                start.assert_not_called()
            else:
                retry_failed_build(job, user=user, base_url=BASE_URL)
                start.assert_called_once()
                job.refresh_from_db()
                assert job.payload["agent"]["config"]["agent_name"] == "asst-old"

    def test_a_pinned_version_s_stored_settings_complete_the_stored_agent(
        self, user, workspace
    ):
        # The version's description is blank, but the settings it stores hold the
        # prompt and the dispatch name: a valid version, so the retry goes ahead.
        from simulate.models import HarnessAgentVersionRuntime

        version = _pinned_livekit_version(user, workspace, "")
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=version.agent_definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "d" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            agent_payload={
                "definition_owner": "connected",
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "agent_name": "stored-desk",
                    "target_system_prompt": "Answer from the stored settings.",
                },
            },
        )
        job = _livekit_build(user, workspace, {}, version=version)

        with patch(AUTHORING), patch(START) as start:
            retry_failed_build(job, user=user, base_url=BASE_URL)

        start.assert_called_once()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert job.payload["agent"]["config"] == {
            "agent_name": "stored-desk",
            "target_system_prompt": "Answer from the stored settings.",
        }

    def test_a_retry_completes_from_the_version_the_build_was_frozen_on(
        self, user, workspace
    ):
        frozen = _pinned_livekit_version(user, workspace, "Greet callers.")
        # The job's own version link names one with nothing to complete from.
        other = frozen.agent_definition.create_version(
            description="", commit_message="v2", status="draft"
        )
        job = _livekit_build(user, workspace, {}, version=other)
        job.payload["metadata"]["build_agent_version_id"] = str(frozen.id)
        job.save(update_fields=["payload"])

        with patch(AUTHORING), patch(START) as start:
            retry_failed_build(job, user=user, base_url=BASE_URL)

        start.assert_called_once()
        job.refresh_from_db()
        assert job.payload["agent"]["config"] == {
            "agent_name": "front-desk",
            "target_system_prompt": "Greet callers.",
        }

    @pytest.mark.parametrize("check", ["pending", "failed", "discarded"])
    def test_a_pinned_version_whose_check_has_not_passed_is_not_built_again(
        self, user, workspace, check
    ):
        # Pinned before builds refused such a version: a retry refuses it as a
        # new build of it is refused, complete settings or not.
        from simulate.models import HarnessAgentVersionRuntime

        version = _pinned_livekit_version(user, workspace, "Greet callers.")
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=version.agent_definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "e" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
            preflight_status=check,
            agent_payload={
                "definition_owner": "connected",
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "agent_name": "stored-desk",
                    "target_system_prompt": "Answer from the stored settings.",
                },
            },
        )
        job = _livekit_build(user, workspace, {}, version=version)

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert refused.value.code == "version_not_ready"
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.payload["agent"]["config"] == {}

    def test_a_shared_legacy_version_never_lends_another_build_its_number(
        self, user, workspace
    ):
        # A legacy row records the first environment's settings; this build's
        # own number is missing, so it is refused rather than given that one.
        from simulate.models import AgentDefinition, HarnessAgentVersionRuntime

        definition = AgentDefinition.objects.create(
            agent_name="Clinic line",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=user.organization,
            workspace=workspace,
        )
        version = definition.create_version(
            description="Answer clinic calls.", commit_message="v1", status="active"
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=definition,
            organization=user.organization,
            workspace=workspace,
            hash="sha256:" + "f" * 64,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PHONE,
            source={"phone_number": "+14155550100"},
            trigger=HarnessAgentVersionRuntime.Trigger.BACKFILL,
            preflight_status=HarnessAgentVersionRuntime.PreflightStatus.LEGACY,
            agent_payload={
                "connector": "phone",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155550100",
                    "target_system_prompt": "Answer clinic calls.",
                },
            },
        )
        job = _failed_build(user, workspace, None)
        own = {
            "connector": "phone",
            "mode": "connect_only",
            "config": {"target_system_prompt": "Answer clinic calls."},
            "secret_refs": {},
        }
        job.payload["agent"] = own
        job.agent_version = version
        job.save(update_fields=["payload", "agent_version"])

        with (
            patch(AUTHORING),
            patch(START) as start,
            pytest.raises(HostedHarnessError) as refused,
        ):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        assert refused.value.code == "phone_number_invalid"
        start.assert_not_called()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.FAILED
        assert job.payload["agent"] == own
