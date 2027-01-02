import base64
import copy
import json
import os
import shlex
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError
from django.db.models import F
from django.utils import timezone

from accounts.models import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import (
    HarnessAgentVersionRuntime,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services.agent_contracts import contract_bytes
from simulate.services.agent_reading_sandbox import reading_job_document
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
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    fail_ignored_design,
    record_cleanup,
    request_cancellation,
)
from simulate.services.hosted_harness_conversation import enqueue_message
from simulate.services.hosted_harness_gateway import (
    _ENTRYPOINT_COMMAND_ID_FILE,
    _SEED_UNKNOWN_GRACE_SECONDS,
    HostedHarnessGateway,
    _ask_harness_to_build,
    _await_seed_accepted,
    _build_start,
    _hold_chat,
    _lock_job_and_attempt,
    _mark_running_once_submitted,
    _sandbox_has_file,
    _seed_contract_for,
    _seed_receipt_read,
    _send_owed_build,
    _settle_seed_wait,
    _take_seed_dispatch,
    chat_held,
    prepare_dispatch_payload,
    seed_decision_pending,
)
from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxNotFoundError,
    SandboxProviderError,
)
from simulate.services.hosted_sandbox.e2b import E2BProcess
from simulate.tasks.harness_agent_versions import (
    DESIGN_READING_DEADLINE_SECONDS,
    read_agent_for_design_review,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_harness_agent_creation import VALUES as _CREATE_VALUES
from simulate.tests.test_harness_agent_creation import _body as _create_body
from simulate.tests.test_harness_agent_creation import _job as _created
from simulate.tests.test_harness_agent_creation import _livekit as _livekit_body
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
from simulate.tests.test_hosted_harness_gateway import (
    _Daytona,
    _Filesystem,
    _Process,
    _Stopped,
)

GATEWAY = "simulate.services.hosted_harness_gateway"
GUEST_FILES = "simulate.services.hosted_sandbox.guest_files"
CONVERSATION = "simulate.services.hosted_harness_conversation"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"
RUNNING = "simulate.temporal.client.hosted_harness_gateway_workflow_running"
AUTHORING = "simulate.services.harness_usage.require_harness_authoring"
READ = "simulate.services.agent_reading_sandbox.read_version_contract"
ACTIVITY_INFO = "tfc.logging.temporal.context.try_activity_info"
ORG_ID = uuid.uuid4()
ENV_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()
READ_KEY = f"agent-contracts/{ORG_ID}/{uuid.uuid4()}/{VERSION_ID}/read.json"
EDITED_KEY = f"environment-contracts/{ORG_ID}/{ENV_ID}/approved.json"
BASE_URL = "https://platform.example.com"


@pytest.fixture(autouse=True)
def old_workflow_closed():
    """A stopped build's previous gateway workflow has returned unless a test says not."""
    with patch(RUNNING, return_value=False) as running:
        yield running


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
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])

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
        assert job.credentials_revoked_through == 1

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


def _recorded_cleanup(gateway, monkeypatch):
    from simulate.services.hosted_harness import record_cleanup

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


def _launched_unseeded(organization, monkeypatch, key):
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")
    payload = hosted_job_payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = ""
    _recorded_cleanup(gateway, monkeypatch)
    with patch(
        f"{GATEWAY}.HostedSourceAcquirer.acquire", return_value=(b"archive", "")
    ):
        attempt = gateway.launch(job, endpoint_base_url=BASE_URL)
    return gateway, attempt


def _approved_and_seeded(organization, attempt):
    job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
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
    return job


# A contract the builder read again, with nothing of the approved reading in it.
REREAD = {"agent": {"name": "the live agent"}}
SEED_RESULT = "/work/authoring/generic-harness/seed-result.json"
# A whole receipt that used the reading, padded with spaces up to the cap, and past it:
# cut at the cap and one byte, the longer one still parses as JSON.
USED_RECEIPT = b'{"seed": "used", "differs": []}'
USED_AT_THE_CAP = USED_RECEIPT.ljust(4096)
USED_PAST_THE_CAP = USED_RECEIPT.ljust(5000)
# A whole receipt that used the reading, with a line separator and a paragraph
# separator inside a string: JSON allows both there unescaped.
USED_WITH_SEPARATORS = json.dumps(
    {"seed": "used", "differs": [], "note": "one two three"},
    ensure_ascii=False,
).encode()


def _counted(cut):
    """What the capped read prints for the bytes ``cut``: its byte count on the first
    line, then the cut in base64, in lines as base64 wraps them."""
    return f"{len(cut)}\n{base64.encodebytes(cut).decode()}"


def _strip_system_path(command: str) -> str:
    if command.startswith("PATH="):
        return command.partition("; ")[2]
    return command


def _head_read(command, download):
    """Answers the capped read (``test -f <path> || ...; head -c <n> <path>``) from
    ``download``, as the sandbox's shell would: the byte count of the file's first
    bytes, then those bytes in base64, or exit 1 with the probe's absence line for a
    missing file. Any other failure raises."""
    words = shlex.split(_strip_system_path(command))
    path, limit = words[2], int(words[words.index("head") + 2])
    try:
        body = download(path)
    except (FileNotFoundError, SandboxNotFoundError):
        return SimpleNamespace(exit_code=1, result="futureagi-path-absent\n")
    return SimpleNamespace(exit_code=0, result=_counted(bytes(body)[:limit]))


def _rereading_sandbox(files):
    served = {"/work/authoring/contract.json": json.dumps(REREAD).encode(), **files}

    def download(path, _timeout):
        if path in served:
            return served[path]
        raise FileNotFoundError(path)

    def exec_(command, **_kwargs):
        if " head -c " not in command:
            raise AssertionError(f"unexpected command: {command}")
        return _head_read(command, lambda path: download(path, None))

    return SimpleNamespace(
        fs=SimpleNamespace(download_file=download),
        process=SimpleNamespace(exec=exec_),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("files", "outcome", "differs"),
    [
        (
            {
                SEED_RESULT: json.dumps(
                    {
                        "seed": "mismatch",
                        "differs": [
                            "version",
                            "evals_sha256",
                            "the live agent",
                            {"agent": "the live agent"},
                        ],
                        "contract": REREAD,
                    }
                ).encode()
            },
            "mismatch",
            ["version", "evals_sha256"],
        ),
        (
            {SEED_RESULT: b'{"seed": "not_accepted", "differs": []}'},
            "not_accepted",
            [],
        ),
        ({}, "receipt_missing", []),
        ({SEED_RESULT: b'{"seed": "the live agent"}'}, "receipt_unreadable", []),
        ({SEED_RESULT: b"not json"}, "receipt_unreadable", []),
        ({SEED_RESULT: b'["used"]'}, "receipt_unreadable", []),
        # Its first bytes parse as used, but the receipt runs past the cap.
        ({SEED_RESULT: USED_PAST_THE_CAP}, "receipt_unreadable", []),
    ],
)
def test_a_design_not_used_says_what_the_builder_did_with_it(
    organization, monkeypatch, files, outcome, differs
):
    _gateway, attempt = _launched_unseeded(organization, monkeypatch, uuid.uuid4().hex)
    _approved_and_seeded(organization, attempt)

    HostedHarnessGateway._sync_authoring_progress(attempt, _rereading_sandbox(files))

    attempt.refresh_from_db()
    failure = attempt.terminal_failure
    assert failure["code"] == "approved_design_not_used"
    assert failure["details"] == {
        "seed_outcome": outcome,
        "seed_differs": differs,
        "set_by": "platform",
    }
    assert "the live agent" not in json.dumps(failure)


@pytest.mark.django_db
def test_a_design_not_used_found_later_carries_the_build_start(
    organization, monkeypatch
):
    _gateway, attempt = _launched_unseeded(organization, monkeypatch, uuid.uuid4().hex)
    _approved_and_seeded(organization, attempt)
    snapshot = _snapshot("accepted", contract=True)
    attempt.sandbox_runtime = {
        **(attempt.sandbox_runtime or {}),
        "build_start": snapshot,
    }
    attempt.save(update_fields=["sandbox_runtime"])

    HostedHarnessGateway._sync_authoring_progress(
        attempt,
        _rereading_sandbox({SEED_RESULT: b'{"seed": "not_accepted", "differs": []}'}),
    )

    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "approved_design_not_used"
    assert attempt.terminal_failure["details"] == {
        "seed_outcome": "not_accepted",
        "seed_differs": [],
        "build_start": snapshot,
        "set_by": "platform",
    }


@pytest.mark.django_db
def test_a_build_that_did_not_use_its_approved_design_fails(organization, monkeypatch):
    gateway, attempt = _launched_unseeded(organization, monkeypatch, "design-ignored")
    _approved_and_seeded(organization, attempt)
    sandbox = _rereading_sandbox({})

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


GOLDEN_RECORD_INPUTS = Path(__file__).parent / "golden" / "seed_record_inputs"
GOLDEN_ARCHIVE_ID = "4f6d2b1e-8a3c-4e5f-9b7a-1c2d3e4f5a6b"
# What agent-learning-kit's seed_contract.record_for reads from a job document, with
# what its provider profile (provider_profile_source, _load_provider_import_profile)
# reads from the agent's own config. A field the document lacks is left out.
RECORD_INPUT_FIELDS = (
    ("agent", "mode"),
    ("agent", "connector"),
    ("agent", "config", "agent_name"),
    ("agent", "config", "target_system_prompt"),
    ("agent", "config", "phone_number"),
    ("source", "kind"),
    ("source", "repository"),
    ("source", "commit_sha"),
    ("source", "archive_artifact_id"),
    ("source", "subfolder"),
    ("metadata", "available_evals"),
    ("metadata", "generic_harness_v1"),
)


def _record_inputs(document):
    reduced = {}
    for path in RECORD_INPUT_FIELDS:
        value = document
        for name in path:
            if not isinstance(value, dict) or name not in value:
                break
            value = value[name]
        else:
            target = reduced
            for name in path[:-1]:
                target = target.setdefault(name, {})
            target[path[-1]] = value
    return reduced


def _golden_evals(_organization, _workspace, modality, *, artifact_level=None):
    """The catalogue with nothing of the organization or workspace in it, so the
    documents are the same on every run. ``artifact_level`` is accepted as the
    real catalogue takes it; the golden catalogue does not depend on it."""
    kinds = {"task_completion": ("voice", "text"), "tone": ("voice",)}
    return [
        {
            "name": name,
            "description": f"{name} check",
            "required_keys": [],
            "modality": modality,
            "source": "platform",
            "tags": [],
            "credits_per_run": 1,
            "charges_judge_tokens": False,
        }
        for name, offered_for in kinds.items()
        if modality in offered_for
    ]


def _golden_archive():
    return _create_body(
        values=_CREATE_VALUES,
        source={"kind": "archive", "archive_artifact_id": GOLDEN_ARCHIVE_ID},
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("agent", "body"),
    [("archive", _golden_archive), ("livekit", _livekit_body)],
    ids=["archive", "livekit"],
)
def test_the_reading_and_the_build_it_seeds_send_the_golden_record_inputs(
    client,  # noqa: F811
    workspace,
    gates,  # noqa: F811
    settings,
    agent,
    body,
):
    """The documents a reading and the build it seeds are dispatched with, cut to what
    record_for reads, equal the golden files agent-learning-kit checks record_for on
    (see golden/seed_record_inputs/README.md). Needs no agent-learning-kit here."""
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_DESIGN_REVIEW_ENABLED = False
    job = _created(_create(client, workspace, body()))
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=job.agent_version_id
    )
    seeded = {
        **job.payload,
        "metadata": {**(job.payload.get("metadata") or {}), "seeded_contract": True},
    }

    with patch(
        "simulate.services.harness_evals.offered_evals", side_effect=_golden_evals
    ):
        documents = {
            "reading": reading_job_document(runtime.agent_definition, runtime),
            "build": prepare_dispatch_payload(seeded, {}, job=job),
        }

    for side, document in documents.items():
        rebuilt = _record_inputs(document)
        golden = json.loads(
            (GOLDEN_RECORD_INPUTS / f"{agent}_{side}.json").read_text(encoding="utf-8")
        )
        assert rebuilt == golden, (
            f"{agent}_{side}.json differs; rebuilt:\n"
            + json.dumps(rebuilt, indent=2, sort_keys=True)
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


SEED_ACCEPTED = "/work/authoring/.futureagi-seed-accepted"
SEED_RESULT = "/work/authoring/generic-harness/seed-result.json"
FAILURE_FILE = "/work/authoring/failure.json"
WORKSPACE_CONTRACT = "/work/authoring/contract.json"
WORKSPACE_WORLD = "/work/authoring/manifest.json"
WORKSPACE_COMPOSITION = "/work/authoring/composition.json"
WORKSPACE_FILES = (WORKSPACE_CONTRACT, WORKSPACE_WORLD, WORKSPACE_COMPOSITION)
# What a file in the workspace holds; none of it may reach what the platform records.
WORKSPACE_BODY = json.dumps({"agent": {"name": "the live agent"}}).encode()
APPROVED_SEED_KEY = "environment-contracts/org/job/approved.json"


def _snapshot(
    wait_outcome,
    *,
    contract=False,
    world=False,
    failure=False,
    composition=False,
    design=False,
    adaptation=False,
):
    """What a seeded build records when its wait ends: booleans and the outcome only."""
    return {
        "job_kinds": {
            "design": design,
            "adaptation": adaptation,
            "composition": composition,
        },
        "workspace_had": {"contract": contract, "world": world, "failure": failure},
        "seed_mark_seen": wait_outcome == "accepted",
        "wait_outcome": wait_outcome,
    }


class _SeedFilesystem(_Filesystem):
    """A sandbox whose build command marks the handed reading accepted on the given
    poll, or refuses it, and whose builder may already have decided on it. Of the
    workspace's files, only those in ``present`` are there. With ``not_found``, its
    download_file reports a missing file as Daytona does; the capped read answers it as
    absent either way (see _head_read). Whether a file is there is asked
    with the existence probe (see _SeedProcess): each probe of the mark is a poll, and
    the next ``probe_errors`` of them fail without an answer. The next
    ``receipt_errors`` reads of the receipt fail for a reason other than its absence.
    A check in ``on_poll`` that fails is raised past the probe's own handling, so it
    fails the test instead of reading as a probe not known yet."""

    def __init__(
        self,
        events,
        *,
        accepted_on,
        refused,
        receipt=None,
        not_found=False,
        present=(),
    ):
        super().__init__()
        self.events = events
        self.accepted_on = accepted_on
        self.refused = refused
        self.receipt = receipt
        self.not_found = not_found
        self.present = set(present)
        self.polls = 0
        self.on_poll = None
        self.probe_errors = 0
        self.receipt_errors = 0

    def _missing(self, path):
        if self.not_found:
            return SandboxNotFoundError(f"{path} not found", status_code=404)
        return FileNotFoundError(path)

    def exists(self, path):
        if path == SEED_ACCEPTED:
            if self.probe_errors:
                self.probe_errors -= 1
                raise SandboxProviderError("toolbox unavailable", status_code=502)
            self.polls += 1
            self.events.append(("poll", self.polls))
            if self.on_poll is not None:
                try:
                    self.on_poll(self.polls)
                except Exception as exc:
                    raise _CallbackFailed(f"poll {self.polls}: {exc!r}") from exc
            return self.accepted_on is not None and self.polls >= self.accepted_on
        if path == SEED_RESULT:
            return self.receipt is not None
        if path == FAILURE_FILE:
            return self.refused
        return path in WORKSPACE_FILES and path in self.present

    def download_file(self, path, timeout=None):
        if path == SEED_ACCEPTED:
            raise AssertionError("the mark is probed, never read")
        if path == SEED_RESULT:
            if self.receipt_errors:
                self.receipt_errors -= 1
                raise SandboxProviderError("toolbox unavailable", status_code=502)
            if isinstance(self.receipt, bytes):
                return self.receipt
            if self.receipt is not None:
                return json.dumps(self.receipt).encode()
            raise self._missing(path)
        if path == FAILURE_FILE:
            if self.refused:
                return b'{"code": "seed_contract_invalid"}'
            raise self._missing(path)
        if path in WORKSPACE_FILES:
            if path in self.present:
                return WORKSPACE_BODY
            raise self._missing(path)
        return super().download_file(path, timeout)


class _SeedProcess(_Process):
    """Answers the existence probe (``test -f <path> || ...``) from the seed filesystem,
    as the sandbox's shell would: exit 0 when the file is there, else exit 1 with the
    probe's absence line. The capped read is answered from its download_file (see
    _head_read). Every other command is the stock fake's."""

    def __init__(self, fs):
        super().__init__()
        self.fs = fs

    def exec(self, command, **kwargs):
        if " head -c " in command:
            return _head_read(command, self.fs.download_file)
        body_cmd = _strip_system_path(command)
        if not body_cmd.startswith("test -f "):
            return super().exec(command, **kwargs)
        if self.fs.exists(shlex.split(body_cmd)[2]):
            return SimpleNamespace(exit_code=0, result="")
        return SimpleNamespace(exit_code=1, result="futureagi-path-absent\n")


class _WorkerStopped(BaseException):
    """A worker stopping part way through a launch: nothing in the launch handles it."""


class _CallbackFailed(BaseException):
    """A test's own check that failed inside a probe, raised past the probe's handling
    of provider errors."""


@pytest.mark.django_db
class TestBuildWaitsForTheSeedToBeAccepted:
    """The builder decides on a handed reading once, at its first opening, so it is
    asked to build only after the build command has accepted the reading."""

    @pytest.fixture
    def launch(self, organization, monkeypatch, settings):
        from simulate.services import harness_releases as releases

        settings.ALK_HOSTED_BUILDER_SESSION = True
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = True
        monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
        monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")
        monkeypatch.setattr(f"{GATEWAY}._SEED_ACCEPT_POLL_SECONDS", 0)

        def run(
            *,
            seed=b"{}",
            accepted_on=1,
            refused=False,
            exited=False,
            wait=60,
            receipt=None,
            not_found=False,
            lost=False,
            disappeared=False,
            before=None,
            on_poll=None,
            present=(),
            approved=True,
            ticking=False,
            probe_errors=0,
        ):
            monkeypatch.setattr(f"{GATEWAY}._SEED_ACCEPT_WAIT_SECONDS", wait)
            # Only a build from an approved design waits for the mark.
            monkeypatch.setattr(
                "simulate.services.harness_design_review.approved_seed_key",
                lambda _job: APPROVED_SEED_KEY if approved else "",
            )
            payload = hosted_job_payload()
            payload["source"] = {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            }
            job, _ = create_hosted_job(
                organization, payload, idempotency_key=uuid.uuid4().hex
            )
            events = []
            handed = {
                f"{GATEWAY}._authoring_archive_for": None,
                f"{GATEWAY}._seed_profile_for": None,
                f"{GATEWAY}._seed_contract_for": seed,
                f"{GATEWAY}._extend_command_for": None,
                f"{GATEWAY}._platform_simulator_material": {},
                f"{GATEWAY}._provider_import_authoring_material": ({}, ""),
                f"{GATEWAY}.HostedSourceAcquirer.acquire": (b"source", ""),
                f"{GATEWAY}.PlatformSecretResolver.resolve": {},
                "simulate.services.harness_agent_versions.stamp_built_commit": None,
            }
            for name, value in handed.items():
                monkeypatch.setattr(name, lambda *_a, _value=value, **_k: _value)
            monkeypatch.setattr(
                f"{GATEWAY}._ask_harness_to_build",
                lambda *_a, **_k: events.append("build"),
            )
            for kind in ("release", "adaptation"):
                monkeypatch.setattr(releases, f"{kind}_launch_for", lambda _job: None)
            monkeypatch.setattr(
                f"{GATEWAY}.resolve_authored_connector",
                lambda payload, _archive: payload,
            )
            gateway = object.__new__(HostedHarnessGateway)
            gateway.client = _Daytona()
            gateway.client.sandbox.fs = _SeedFilesystem(
                events,
                accepted_on=accepted_on,
                refused=refused,
                receipt=receipt,
                not_found=not_found,
                present=present,
            )
            gateway.client.sandbox.process = _SeedProcess(gateway.client.sandbox.fs)
            gateway.client.sandbox.fs.probe_errors = probe_errors
            if on_poll is not None:
                gateway.client.sandbox.fs.on_poll = lambda polls: on_poll(
                    gateway, job, polls
                )
            if exited:
                gateway.client.sandbox.process.command_exit_code = 78
            if lost or disappeared:

                def gone(*_args, **_kwargs):
                    if lost:
                        raise SandboxNotFoundError("sandbox not found", status_code=404)
                    raise SandboxProviderError(
                        "E2B command 'command-1' disappeared without an exit marker"
                    )

                gateway.client.sandbox.process.get_session_command = gone
            gateway.snapshot = "alk-hosted-v1"
            gateway.snapshot_digest = ""
            if before is not None:
                before(job)
            with monkeypatch.context() as during_launch:
                if ticking:
                    # For the launch only: at wait=10 the bound runs out after one
                    # full pass over the sandbox and part of the next.
                    during_launch.setattr(f"{GATEWAY}.time", _ticking_time())
                attempt = gateway.launch(job, endpoint_base_url=BASE_URL)
            return gateway, attempt, events

        return run

    def test_the_build_is_asked_for_only_once_the_mark_is_there(self, launch):
        _gateway, attempt, events = launch(accepted_on=4)

        assert events == [("poll", 1), ("poll", 2), ("poll", 3), ("poll", 4), "build"]
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert attempt.terminal_failure is None

    def test_a_mark_that_never_comes_fails_the_attempt_without_a_build(self, launch):
        _gateway, attempt, events = launch(accepted_on=None, wait=10, ticking=True)

        # One full pass found every file absent; the bound ends part way through the
        # next, which found nothing either.
        assert events == [("poll", 1), ("poll", 2)]
        attempt.refresh_from_db()
        assert not chat_held(attempt)
        assert attempt.terminal_failure == {
            "domain": "infrastructure",
            "stage": "understanding_agent",
            "code": "seed_not_accepted_in_time",
            "message": (
                "The build did not start from the approved design in time; "
                "try the build again"
            ),
            "retryable": True,
            "details": {
                "build_start": _snapshot("timed_out"),
                "set_by": "platform",
            },
        }

    @pytest.mark.parametrize(
        ("bound", "polls"),
        [({"wait": 0}, []), ({"wait": 10, "probe_errors": 1}, [("poll", 1)])],
        ids=["no-full-pass", "probe-not-known"],
    )
    def test_a_bound_that_ends_without_knowing_leaves_the_build_to_the_poll(
        self, launch, bound, polls
    ):
        _gateway, attempt, events = launch(accepted_on=None, ticking=True, **bound)

        # A spent bound asks the sandbox nothing more. Without a full pass that found
        # every file absent, with no probe since that could not tell, the launch
        # records nothing and the dispatch keeps waiting, with chat out.
        assert events == polls
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert "build_start" not in attempt.sandbox_runtime
        assert seed_decision_pending(attempt)

    def test_a_mark_that_never_comes_is_recorded_before_chat_is_let_in(
        self, launch, monkeypatch
    ):
        started = _chat_starts(monkeypatch)
        seen_at_release = []

        def take(attempt, **kwargs):
            taken = _take_seed_dispatch(attempt, **kwargs)
            current = HostedHarnessAttempt.no_workspace_objects.get(id=attempt.id)
            seen_at_release.append(
                (
                    (current.terminal_failure or {}).get("code"),
                    chat_held(current) or seed_decision_pending(current),
                )
            )
            return taken

        monkeypatch.setattr(f"{GATEWAY}._take_seed_dispatch", take)
        gateway, attempt, _events = launch(accepted_on=None, wait=10, ticking=True)

        # The failure and the release land in one transaction, never one alone.
        assert seen_at_release == [("seed_not_accepted_in_time", False)]
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert not chat_held(attempt)
        # Failed and ended by its next poll: no message is delivered into it.
        assert _ensure_chat(gateway, attempt.job) is None
        assert started == []

    def test_a_mark_that_never_comes_ends_the_build(self, launch, monkeypatch):
        gateway, attempt, _events = launch(accepted_on=None, wait=10, ticking=True)
        _recorded_cleanup(gateway, monkeypatch)
        monkeypatch.setattr(
            gateway, "inspect", lambda _current: {"exit_code": None, "logs": ""}
        )

        job = gateway.reconcile_completed(attempt)

        assert job.state == HostedHarnessJob.State.FAILED
        assert (job.failure["code"], job.failure["retryable"]) == (
            "seed_not_accepted_in_time",
            True,
        )

    @pytest.mark.parametrize(
        ("ending", "snapshot"),
        [
            ({"refused": True}, _snapshot("refused", failure=True)),
            ({"exited": True}, _snapshot("ended")),
        ],
        ids=["refused", "exited"],
    )
    def test_a_command_that_refuses_or_ends_first_is_not_asked_to_build(
        self, launch, monkeypatch, ending, snapshot
    ):
        started = _chat_starts(monkeypatch)
        gateway, attempt, events = launch(accepted_on=None, **ending)

        assert events == [("poll", 1)]
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert attempt.terminal_failure is None
        assert attempt.sandbox_runtime["build_start"] == snapshot
        # The hold is kept, not let go, and runs out on its own end time.
        assert chat_held(attempt)
        assert not chat_held(attempt, now=timezone.now() + timedelta(seconds=91))
        assert not seed_decision_pending(attempt)
        # Its terminal stage keeps chat out past the hold's end, until its poll ends it.
        assert attempt.terminal_stage == "failed"
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        assert _ensure_chat(gateway, attempt.job) is None
        assert started == []

    def test_a_build_with_no_seed_is_asked_at_once(self, launch):
        _gateway, attempt, events = launch(seed=None)

        assert events == ["build"]
        assert attempt.state == HostedHarnessAttempt.State.RUNNING

    def test_a_seeded_build_without_an_approved_design_is_asked_at_once(self, launch):
        # The version's stored reading is still handed over; only a build from an
        # approved design waits for the mark.
        gateway, attempt, events = launch(approved=False, accepted_on=None)

        assert events == ["build"]
        submitted = gateway.client.sandbox.process.session_request.command
        assert "--seed-contract" in submitted
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert attempt.terminal_failure is None
        assert "build_start" not in (attempt.sandbox_runtime or {})
        assert not chat_held(attempt)
        assert not seed_decision_pending(attempt)

    @pytest.mark.parametrize("accepted_on", [1, 2], ids=["with-the-mark", "before-it"])
    def test_a_cancel_during_the_wait_asks_nothing(self, launch, accepted_on):
        def cancel(_gateway, job, _polls):
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                cancel_requested_at=timezone.now()
            )

        _gateway, attempt, events = launch(accepted_on=accepted_on, on_poll=cancel)

        # Seen on the next pass, or after the mark, before the build is asked for.
        assert events == [("poll", 1)]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert not seed_decision_pending(attempt)
        # The cancel ends the attempt; the hold runs out on its own end.
        assert chat_held(attempt)

    def test_a_slow_submission_still_gets_the_whole_bound(self, launch, monkeypatch):
        clock = SimpleNamespace(now=1000.0)
        monkeypatch.setattr(
            f"{GATEWAY}.time",
            SimpleNamespace(monotonic=lambda: clock.now, sleep=lambda _seconds: None),
        )
        upload = _SeedFilesystem.upload_file

        def slow_upload(fs, content, path):
            if path == _ENTRYPOINT_COMMAND_ID_FILE:
                # Longer than the whole bound.
                clock.now += 120
            upload(fs, content, path)

        monkeypatch.setattr(_SeedFilesystem, "upload_file", slow_upload)

        _gateway, attempt, events = launch(accepted_on=3)

        assert events == [("poll", 1), ("poll", 2), ("poll", 3), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None

    @pytest.mark.parametrize(
        "receipt",
        [b'{"seed": "us', USED_PAST_THE_CAP],
        ids=["truncated", "used-past-the-cap"],
    )
    def test_a_receipt_never_read_whole_is_named_when_the_wait_times_out(
        self, launch, monkeypatch, receipt
    ):
        gateway, attempt, events = launch(
            accepted_on=None, wait=10, ticking=True, receipt=receipt
        )

        # A receipt that is there but cannot be read decides nothing, and is known:
        # the wait times out at the launch's own bound, naming it.
        assert "build" not in events
        attempt.refresh_from_db()
        assert not seed_decision_pending(attempt)
        assert attempt.terminal_failure["code"] == "seed_not_accepted_in_time"
        assert attempt.terminal_failure["details"] == {
            "build_start": _snapshot("timed_out"),
            "last_receipt": "receipt_unreadable",
            "set_by": "platform",
        }
        self._polled_while_running(gateway, monkeypatch)
        ended = gateway.reconcile_completed(attempt)

        assert ended.state == HostedHarnessJob.State.FAILED

    @pytest.mark.parametrize(
        "receipt",
        [b'{"seed": "us', USED_PAST_THE_CAP],
        ids=["truncated", "used-past-the-cap"],
    )
    def test_a_poll_that_reads_a_receipt_it_cannot_parse_times_out_at_the_hold_end(
        self, launch, monkeypatch, receipt
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        files = gateway.client.sandbox.fs
        files.receipt = receipt
        self._polled_while_running(gateway, monkeypatch)

        # Inside the hold, nothing decides it yet.
        assert gateway.reconcile_completed(attempt) is None
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)

        # Past the hold's own end, with no grace after it, the wait times out.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        ended = gateway.reconcile_completed(attempt)

        assert "build" not in files.events
        assert ended.state == HostedHarnessJob.State.FAILED
        attempt.refresh_from_db()
        assert attempt.terminal_failure["code"] == "seed_not_accepted_in_time"
        assert attempt.terminal_failure["details"] == {
            "build_start": _snapshot("timed_out"),
            "last_receipt": "receipt_unreadable",
            "set_by": "platform",
        }

    def _stopped_in_the_wait(self, launch, **kwargs):
        """A launch whose worker stops during the wait, after the first poll."""
        stopped = {}

        def stop(gateway, job, polls):
            stopped.update(gateway=gateway, job=job)
            if polls == 1:
                raise _WorkerStopped

        with pytest.raises(_WorkerStopped):
            launch(on_poll=stop, **kwargs)
        attempt = HostedHarnessAttempt.no_workspace_objects.get(job=stopped["job"])
        return stopped["gateway"], stopped["job"], attempt

    def test_a_launch_that_stops_in_the_wait_leaves_the_build_to_the_next_poll(
        self, launch, monkeypatch
    ):
        started = _chat_starts(monkeypatch)
        gateway, job, attempt = self._stopped_in_the_wait(launch, accepted_on=2)
        events = gateway.client.sandbox.fs.events

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert seed_decision_pending(attempt)
        # Past the hold's own end, chat still waits for the decision.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        assert _ensure_chat(gateway, job) is None
        assert started == []
        _recorded_cleanup(gateway, monkeypatch)
        monkeypatch.setattr(
            gateway, "inspect", lambda _current: {"exit_code": None, "logs": ""}
        )

        assert gateway.reconcile_completed(attempt) is None
        assert gateway.reconcile_completed(attempt) is None

        # Asked for once, by the first poll; the second has nothing left to decide.
        assert events == [("poll", 1), ("poll", 2), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert attempt.sandbox_runtime["build_start"] == _snapshot("accepted")
        assert not seed_decision_pending(attempt)
        assert _ensure_chat(gateway, job) == "started"
        assert started == [attempt.id]

    def test_a_launch_that_stops_in_the_wait_times_out_on_a_poll_after_the_hold(
        self, launch, monkeypatch
    ):
        gateway, job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        events = gateway.client.sandbox.fs.events
        _recorded_cleanup(gateway, monkeypatch)
        monkeypatch.setattr(
            gateway, "inspect", lambda _current: {"exit_code": None, "logs": ""}
        )

        # Inside the bound and its margin, nothing decides it yet.
        assert gateway.reconcile_completed(attempt) is None
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)
        assert _ensure_chat(gateway, job) is None

        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        ended = gateway.reconcile_completed(attempt)

        assert "build" not in events
        assert ended.state == HostedHarnessJob.State.FAILED
        assert (ended.failure["code"], ended.failure["retryable"]) == (
            "seed_not_accepted_in_time",
            True,
        )

    def test_a_build_request_still_owed_is_sent_by_the_next_poll(
        self, launch, monkeypatch
    ):
        started = _chat_starts(monkeypatch)
        self._sent_for_real(monkeypatch)
        asked = []

        def build(job, attempt, endpoint_base_url, **kwargs):
            asked.append(endpoint_base_url)
            if len(asked) == 1:
                raise _WorkerStopped
            _ask_harness_to_build(job, attempt, endpoint_base_url, **kwargs)

        gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        # Owed, no longer waiting: the hold has gone, and the owed request keeps chat
        # out until it is sent.
        assert not self._build_requests(attempt).exists()
        assert not chat_held(attempt)
        assert seed_decision_pending(attempt)
        assert _ensure_chat(gateway, job) is None
        assert started == []
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None
        assert self._build_requests(attempt).count() == 1
        assert gateway.reconcile_completed(attempt) is None

        # Stored once, by the first poll; the second has nothing left to send.
        assert self._build_requests(attempt).count() == 1
        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None
        assert not seed_decision_pending(attempt)
        assert _ensure_chat(gateway, job) == "started"
        assert started == [attempt.id]

    def test_a_launch_that_stops_after_the_decision_keeps_chat_out_until_the_send(
        self, launch, monkeypatch
    ):
        started = _chat_starts(monkeypatch)
        self._sent_for_real(monkeypatch)
        stopped = {}

        def take_then_stop(attempt, **kwargs):
            taken = _take_seed_dispatch(attempt, **kwargs)
            if kwargs.get("ask"):
                # The decision is written; the worker stops before the request is sent.
                raise _WorkerStopped
            return taken

        def keep(gateway, job, _polls):
            stopped.update(gateway=gateway, job=job)

        def before(_job):
            # The real request, set after the fixture's own stand-in, which it replaces.
            monkeypatch.setattr(
                f"{GATEWAY}._ask_harness_to_build", _ask_harness_to_build
            )
            monkeypatch.setattr(f"{GATEWAY}._take_seed_dispatch", take_then_stop)

        with pytest.raises(_WorkerStopped):
            launch(accepted_on=1, on_poll=keep, before=before)
        gateway, job = stopped["gateway"], stopped["job"]
        attempt = HostedHarnessAttempt.no_workspace_objects.get(job=job)
        assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "ask_owed"
        assert not self._build_requests(attempt).exists()
        # The hold went with the decision; the request still owed keeps chat out.
        assert not chat_held(attempt)
        assert _ensure_chat(gateway, job) is None
        assert started == []
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None
        assert self._build_requests(attempt).count() == 1
        assert gateway.reconcile_completed(attempt) is None

        assert self._build_requests(attempt).count() == 1
        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None
        assert _ensure_chat(gateway, job) == "started"
        assert started == [attempt.id]

    def _owed_after_a_stop(self, launch, monkeypatch, build):
        """A launch whose worker stops as it sends the build request it decided on,
        leaving the request owed; ``build`` stands in for the request."""
        stopped = {}

        def keep(gateway, job, _polls):
            stopped.update(gateway=gateway, job=job)

        with pytest.raises(_WorkerStopped):
            launch(
                accepted_on=1,
                on_poll=keep,
                # Set after the fixture's own stand-in, which it replaces.
                before=lambda _job: monkeypatch.setattr(
                    f"{GATEWAY}._ask_harness_to_build", build
                ),
            )
        attempt = HostedHarnessAttempt.no_workspace_objects.get(job=stopped["job"])
        assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "ask_owed"
        return stopped["gateway"], stopped["job"], attempt

    @staticmethod
    def _polled_while_running(gateway, monkeypatch):
        _recorded_cleanup(gateway, monkeypatch)
        monkeypatch.setattr(
            gateway, "inspect", lambda _current: {"exit_code": None, "logs": ""}
        )

    def test_a_poll_that_cannot_tell_whether_the_mark_is_there_records_nothing(
        self, launch, monkeypatch
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=2)
        files = gateway.client.sandbox.fs
        self._polled_while_running(gateway, monkeypatch)
        # Past the hold's end, where a pass that found no mark would time out.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        files.probe_errors = 1

        assert gateway.reconcile_completed(attempt) is None

        attempt.refresh_from_db()
        assert files.events == [("poll", 1)]
        assert attempt.terminal_failure is None
        assert "build_start" not in attempt.sandbox_runtime
        assert seed_decision_pending(attempt)

        assert gateway.reconcile_completed(attempt) is None

        # The next poll finds the mark and asks for the build.
        assert files.events == [("poll", 1), ("poll", 2), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert attempt.sandbox_runtime["build_start"] == _snapshot("accepted")
        assert not seed_decision_pending(attempt)

    def test_a_receipt_read_that_fails_after_the_mark_is_used_records_nothing(
        self, launch, monkeypatch
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        files = gateway.client.sandbox.fs
        self._polled_while_running(gateway, monkeypatch)
        # The opening used the reading, which used up the mark, and its receipt
        # cannot be read once; the hold's end has passed.
        files.receipt = {"seed": "used", "differs": []}
        files.receipt_errors = 1
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))

        assert gateway.reconcile_completed(attempt) is None

        attempt.refresh_from_db()
        assert files.events == [("poll", 1), ("poll", 2)]
        assert attempt.terminal_failure is None
        assert "build_start" not in attempt.sandbox_runtime
        assert seed_decision_pending(attempt)

        assert gateway.reconcile_completed(attempt) is None

        # The next poll reads the receipt and asks for the build.
        assert files.events == [("poll", 1), ("poll", 2), ("poll", 3), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert attempt.sandbox_runtime["build_start"] == _snapshot("decided_used")
        assert not seed_decision_pending(attempt)

    def test_a_poll_that_still_cannot_tell_after_the_grace_times_out(
        self, launch, monkeypatch
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        files = gateway.client.sandbox.fs
        self._polled_while_running(gateway, monkeypatch)
        grace = _SEED_UNKNOWN_GRACE_SECONDS
        # Inside the grace past the hold's end, a probe that cannot tell decides
        # nothing.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=grace - 60))
        files.probe_errors = 1

        assert gateway.reconcile_completed(attempt) is None

        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)

        # Past it, the poll times the wait out and names the probe as unknown.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=grace + 1))
        files.probe_errors = 1
        ended = gateway.reconcile_completed(attempt)

        assert files.events == [("poll", 1)]
        assert ended.state == HostedHarnessJob.State.FAILED
        assert (ended.failure["code"], ended.failure["retryable"]) == (
            "seed_not_accepted_in_time",
            True,
        )
        attempt.refresh_from_db()
        assert attempt.terminal_failure["details"] == {
            "build_start": _snapshot("timed_out"),
            "probe": "unknown",
            "set_by": "platform",
        }

    @pytest.mark.parametrize("owed", [True, False], ids=["owed", "on-the-mark"])
    def test_a_build_request_the_poll_cannot_send_ends_the_attempt(
        self, launch, monkeypatch, owed
    ):
        asked = []

        def build(_job, _attempt, endpoint_base_url, **_kwargs):
            asked.append(endpoint_base_url)
            if owed and len(asked) == 1:
                raise _WorkerStopped
            raise HostedHarnessError(
                "conversation_closed", "This conversation is closed."
            )

        if owed:
            gateway, _job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        else:
            gateway, _job, attempt = self._stopped_in_the_wait(
                launch,
                accepted_on=2,
                before=lambda _job: monkeypatch.setattr(
                    f"{GATEWAY}._ask_harness_to_build", build
                ),
            )
        self._polled_while_running(gateway, monkeypatch)

        ended = gateway.reconcile_completed(attempt)

        assert ended.state == HostedHarnessJob.State.FAILED
        assert ended.failure["code"] == "build_request_not_sent"
        attempt.refresh_from_db()
        assert attempt.terminal_failure["details"]["cause"] == "conversation_closed"
        assert attempt.terminal_failure["details"]["set_by"] == "platform"
        assert "seed_dispatch" not in attempt.sandbox_runtime
        sent = list(asked)
        # A later poll has nothing left to send.
        gateway.reconcile_completed(attempt)
        assert asked == sent

    @pytest.mark.parametrize(
        "seen_before_the_lock", [True, False], ids=["seen-early", "seen-under-lock"]
    )
    def test_a_poll_after_a_cancel_asks_nothing(
        self, launch, monkeypatch, seen_before_the_lock
    ):
        gateway, job, attempt = self._stopped_in_the_wait(launch, accepted_on=2)
        events = gateway.client.sandbox.fs.events
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=timezone.now()
        )
        if not seen_before_the_lock:
            # The cancel lands after the checks made before the decision's write.
            monkeypatch.setattr(f"{GATEWAY}._cancel_requested", lambda _job_id: False)
        self._polled_while_running(gateway, monkeypatch)
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))

        assert gateway.reconcile_completed(attempt) is None

        assert "build" not in events
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert "seed_dispatch" not in attempt.sandbox_runtime
        # Chat stays out a little longer, until the cancel ends the attempt.
        assert chat_held(attempt)

    def test_a_build_request_still_owed_after_a_cancel_is_dropped(
        self, launch, monkeypatch
    ):
        asked = []

        def build(_job, _attempt, endpoint_base_url, **_kwargs):
            asked.append(endpoint_base_url)
            raise _WorkerStopped

        gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=timezone.now()
        )
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None

        assert asked == [BASE_URL]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert chat_held(attempt)

    @staticmethod
    def _sent_for_real(monkeypatch):
        """Build requests go into the job's conversation as they would; nothing is
        woken. Returns the conversations each wake was asked for, in order."""
        woken = []
        monkeypatch.setattr(
            f"{CONVERSATION}.environment_authoring_revision", lambda _job: ""
        )
        monkeypatch.setattr(
            "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
            lambda conversation_id, *_args, **_kwargs: woken.append(conversation_id),
        )
        return woken

    @staticmethod
    def _build_requests(attempt):
        return HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job_id=attempt.job_id,
            client_request_id=f"build-{attempt.id}",
        )

    def test_a_request_whose_write_does_not_commit_is_sent_once_by_the_next_poll(
        self, launch, monkeypatch, django_capture_on_commit_callbacks
    ):
        woken = self._sent_for_real(monkeypatch)
        asked = []

        def build(job, attempt, endpoint_base_url, **kwargs):
            _ask_harness_to_build(job, attempt, endpoint_base_url, **kwargs)
            asked.append(endpoint_base_url)
            if len(asked) == 1:
                # The request is in; the write that clears it never commits.
                raise _WorkerStopped

        with django_capture_on_commit_callbacks(execute=True):
            gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        # The request and its clearing are one write: neither stands, and nothing is
        # woken for it.
        assert not self._build_requests(attempt).exists()
        assert woken == []
        self._polled_while_running(gateway, monkeypatch)

        for _poll in range(2):
            with django_capture_on_commit_callbacks(execute=True):
                assert gateway.reconcile_completed(attempt) is None

        assert asked == [BASE_URL, BASE_URL]
        assert self._build_requests(attempt).count() == 1
        # Woken once, after the write that committed.
        conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
        assert woken == [str(conversation.id)]
        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None

    def test_a_request_already_in_the_conversation_is_cleared_without_a_failure(
        self, launch, monkeypatch, django_capture_on_commit_callbacks
    ):
        woken = self._sent_for_real(monkeypatch)
        asked = []

        def build(job, attempt, endpoint_base_url, **kwargs):
            asked.append(endpoint_base_url)
            if len(asked) == 1:
                raise _WorkerStopped
            _ask_harness_to_build(job, attempt, endpoint_base_url, **kwargs)

        gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        # In the conversation already, as asked from the job as it was then; the job
        # has changed since, so a request made now would read differently.
        enqueue_message(
            job,
            content="Build the test environment for this agent, with 1 scenarios.",
            client_request_id=f"build-{attempt.id}",
            payload={"from_platform": True},
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            scenario_count=job.scenario_count + 2
        )
        self._polled_while_running(gateway, monkeypatch)

        with django_capture_on_commit_callbacks(execute=True):
            assert gateway.reconcile_completed(attempt) is None

        # Taken as sent: not asked again, and nothing recorded over its content.
        assert asked == [BASE_URL]
        assert self._build_requests(attempt).count() == 1
        # Chat was kept out while it was owed: the harness is woken once the write
        # that clears it commits.
        conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
        assert woken == [str(conversation.id)]
        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None

    @staticmethod
    def _stops_at_the_first_send():
        """A build request whose first send stops the worker; later ones go in as
        they would. Returns the base URLs each send was asked for, and the request."""
        asked = []

        def build(job, attempt, endpoint_base_url, **kwargs):
            asked.append(endpoint_base_url)
            if len(asked) == 1:
                raise _WorkerStopped
            _ask_harness_to_build(job, attempt, endpoint_base_url, **kwargs)

        return asked, build

    def test_a_client_message_under_the_request_id_is_not_taken_as_sent(
        self, launch, monkeypatch, django_capture_on_commit_callbacks
    ):
        woken = self._sent_for_real(monkeypatch)
        _asked, build = self._stops_at_the_first_send()
        gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        # Under the attempt's request id, but not sent by the platform.
        enqueue_message(
            job, content="Build it", client_request_id=f"build-{attempt.id}"
        )

        # From the launch: not taken as sent, so the request stays owed and chat out.
        with (
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(HostedHarnessError),
        ):
            _send_owed_build(job, attempt, BASE_URL)

        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "ask_owed"
        assert seed_decision_pending(attempt)
        assert woken == []
        self._polled_while_running(gateway, monkeypatch)

        # From a poll: the platform's request cannot go in under that id, so the
        # attempt fails once, with the request dropped.
        ended = gateway.reconcile_completed(attempt)

        assert ended.state == HostedHarnessJob.State.FAILED
        assert ended.failure["code"] == "build_request_not_sent"
        attempt.refresh_from_db()
        assert (
            attempt.terminal_failure["details"]["cause"]
            == "conversation_idempotency_conflict"
        )
        assert "seed_dispatch" not in attempt.sandbox_runtime
        [message] = self._build_requests(attempt)
        assert "from_platform" not in message.payload

    def test_a_client_cannot_send_under_the_build_request_id(
        self, launch, monkeypatch, django_capture_on_commit_callbacks
    ):
        from simulate.serializers.hosted_harness_conversation import (
            HarnessConversationMessageCreateSerializer,
        )

        woken = self._sent_for_real(monkeypatch)
        _asked, build = self._stops_at_the_first_send()
        gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        serializer = HarnessConversationMessageCreateSerializer(
            data={"content": "Build it", "client_request_id": f"build-{attempt.id}"}
        )

        assert not serializer.is_valid()
        assert set(serializer.errors) == {"client_request_id"}
        self._polled_while_running(gateway, monkeypatch)
        with django_capture_on_commit_callbacks(execute=True):
            assert gateway.reconcile_completed(attempt) is None

        # The platform's own request goes in, once, and the harness is woken for it.
        [message] = self._build_requests(attempt)
        assert message.payload["from_platform"] is True
        conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
        assert woken == [str(conversation.id)]
        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None

    def _stopped_before_running(self, launch, monkeypatch, **kwargs):
        """A launch from before the dispatch claim whose worker stops in the write that
        marks the attempt running, once the build command is submitted and its id
        kept: that write does not commit, so the attempt is left provisioning with its
        dispatch waiting. Modelled by a launch that stops as it renews the hold after
        the submission, with its claim then put back to provisioning."""
        stopped = {}
        launch_as_written = HostedHarnessGateway.launch

        def keep(gateway, job, **launch_kwargs):
            stopped.update(gateway=gateway, job=job)
            return launch_as_written(gateway, job, **launch_kwargs)

        def hold_then_stop(attempt, until, *, dispatch_to=None):
            if dispatch_to is None:
                # The hold renewed after the command id is kept.
                raise _WorkerStopped
            _hold_chat(attempt, until, dispatch_to=dispatch_to)

        def before(_job):
            monkeypatch.setattr(HostedHarnessGateway, "launch", keep)
            monkeypatch.setattr(f"{GATEWAY}._hold_chat", hold_then_stop)

        with pytest.raises(_WorkerStopped):
            launch(before=before, **kwargs)
        monkeypatch.setattr(f"{GATEWAY}._hold_chat", _hold_chat)
        gateway, job = stopped["gateway"], stopped["job"]
        HostedHarnessAttempt.no_workspace_objects.filter(job=job).update(
            state=HostedHarnessAttempt.State.PROVISIONING
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.get(job=job)
        assert attempt.state == HostedHarnessAttempt.State.PROVISIONING
        # The command id is kept, not only the mark written before the claim.
        uploads = gateway.client.sandbox.fs.uploads
        assert uploads[_ENTRYPOINT_COMMAND_ID_FILE] == b"command-1"
        assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "waiting"
        return gateway, job, attempt

    @pytest.mark.parametrize(
        "accepted_on", [1, None], ids=["accepted", "never-accepted"]
    )
    def test_a_launch_that_stops_before_running_is_finished_by_the_poll(
        self, launch, monkeypatch, accepted_on
    ):
        started = _chat_starts(monkeypatch)
        gateway, job, attempt = self._stopped_before_running(
            launch, monkeypatch, accepted_on=accepted_on
        )
        events = gateway.client.sandbox.fs.events
        assert events == []
        assert _ensure_chat(gateway, job) is None
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None

        # Marked running by the poll before it decides the dispatch.
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        if accepted_on is None:
            # The hold was renewed with it: the wait times out only after its end,
            # with one failure and no request.
            assert events == [("poll", 1)]
            assert chat_held(attempt)
            assert seed_decision_pending(attempt)
            _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
            ended = gateway.reconcile_completed(attempt)

            assert "build" not in events
            assert ended.state == HostedHarnessJob.State.FAILED
            assert ended.failure["code"] == "seed_not_accepted_in_time"
            assert started == []
            return
        assert events == [("poll", 1), "build"]
        assert gateway.reconcile_completed(attempt) is None

        # Asked for once; the next poll has nothing left to decide.
        assert events == [("poll", 1), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert not seed_decision_pending(attempt)
        assert _ensure_chat(gateway, job) == "started"
        assert started == [attempt.id]

    def test_a_request_owed_on_an_attempt_not_running_is_not_sent(
        self, launch, monkeypatch
    ):
        gateway, job, attempt = self._stopped_before_running(launch, monkeypatch)
        events = gateway.client.sandbox.fs.events
        # Owed while the attempt is still provisioning.
        assert _take_seed_dispatch(attempt, ask=True)

        assert not _send_owed_build(job, attempt, BASE_URL, fail_unsent=True)

        # Nothing asked, nothing failed, and the request is still owed.
        assert "build" not in events
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.PROVISIONING
        assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "ask_owed"
        assert attempt.terminal_failure is None
        self._polled_while_running(gateway, monkeypatch)

        # The poll marks the attempt running, then sends the request, once.
        assert gateway.reconcile_completed(attempt) is None
        assert gateway.reconcile_completed(attempt) is None

        assert events == ["build"]
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None

    @pytest.mark.parametrize("ended_by", ["cancel", "platform", "replaced"])
    def test_a_stopped_or_failed_attempt_is_never_marked_running(
        self, launch, monkeypatch, ended_by
    ):
        _gateway, job, attempt = self._stopped_before_running(launch, monkeypatch)
        if ended_by == "cancel":
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                cancel_requested_at=timezone.now()
            )
        elif ended_by == "platform":
            HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
                terminal_failure={
                    "code": "sandbox_launch_failed",
                    "details": {"set_by": "platform"},
                }
            )
        else:
            # A retry registered a later attempt.
            _move_to_a_later_attempt(job)
        attempt.refresh_from_db()

        assert not _mark_running_once_submitted(attempt, hold=True)

        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.PROVISIONING

    def test_the_promotion_renews_a_hold_that_has_run_out(self, launch, monkeypatch):
        gateway, _job, attempt = self._stopped_before_running(
            launch, monkeypatch, accepted_on=None
        )
        # The hold kept from before the submission has run out by the poll.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None

        # Renewed from now with RUNNING, the wait is not timed out by this poll.
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert chat_held(attempt)
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)

    @pytest.mark.parametrize("ended_by", ["platform", "cancel"])
    def test_a_refused_promotion_is_ended_through_the_poll(
        self, launch, monkeypatch, ended_by
    ):
        started = _chat_starts(monkeypatch)
        gateway, job, attempt = self._stopped_before_running(
            launch, monkeypatch, accepted_on=1
        )
        events = gateway.client.sandbox.fs.events
        if ended_by == "platform":
            # As a poll's progress read records a build that ignored its design.
            fail_ignored_design(attempt, {"seed_outcome": "mismatch"})
        else:
            request_cancellation(job, USER_CANCELED)
        self._polled_while_running(gateway, monkeypatch)

        ended = gateway.reconcile_completed(attempt)

        # Never marked running, never polled for the mark and never asked to build.
        assert events == []
        assert started == []
        attempt.refresh_from_db()
        if ended_by == "platform":
            assert ended.state == HostedHarnessJob.State.FAILED
            assert ended.failure["code"] == "approved_design_not_used"
            assert attempt.state == HostedHarnessAttempt.State.FAILED
            return
        # Left provisioning for the cancel, which ends it with its cleanup.
        assert ended is None
        assert attempt.state == HostedHarnessAttempt.State.PROVISIONING
        assert _ensure_chat(gateway, job) is None
        ended = record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            details={"provider": "test"},
        )
        assert ended.state == HostedHarnessJob.State.CANCELED
        assert events == []

    @pytest.mark.parametrize("marked", [True, False], ids=["marked", "number-only"])
    def test_the_claim_is_refused_for_an_attempt_a_retry_replaced(
        self, launch, monkeypatch, marked
    ):
        seen = {}
        upload = _SeedFilesystem.upload_file

        def replaced_on_upload(fs, content, path):
            upload(fs, content, path)
            if path == _ENTRYPOINT_COMMAND_ID_FILE:
                # A retry supersedes the attempt while its launch is still running,
                # here at the mark written before the claim.
                job = seen["job"]
                if marked:
                    HostedHarnessAttempt.no_workspace_objects.filter(job=job).update(
                        state=HostedHarnessAttempt.State.SUPERSEDED
                    )
                _move_to_a_later_attempt(job)

        monkeypatch.setattr(_SeedFilesystem, "upload_file", replaced_on_upload)

        _gateway, attempt, events = launch(
            accepted_on=1, before=lambda job: seen.update(job=job)
        )

        # Not marked running over the retry, and nothing asked of its sandbox.
        assert events == []
        attempt.refresh_from_db()
        assert attempt.state == (
            HostedHarnessAttempt.State.SUPERSEDED
            if marked
            else HostedHarnessAttempt.State.PROVISIONING
        )
        assert attempt.terminal_failure is None

    @pytest.mark.parametrize(
        ("moved_on", "left_in", "seed"),
        [
            ("replaced", "SUPERSEDED", b"{}"),
            ("replaced", "RUNNING", b"{}"),
            ("taken-back", "PROVISIONING", b"{}"),
            ("ended", "FAILED", b"{}"),
            ("replaced", "RUNNING", None),
        ],
        ids=["marked", "number-only", "taken-back", "ended", "number-only-unseeded"],
    )
    def test_a_claim_that_no_longer_stands_after_the_submission_asks_nothing_more(
        self, launch, monkeypatch, moved_on, left_in, seed
    ):
        state = getattr(HostedHarnessAttempt.State, left_in)
        seen = {"submitted": 0}
        upload = _SeedFilesystem.upload_file
        submit = _Process.execute_session_command

        def counted(process, session_id, request):
            seen["submitted"] += 1
            return submit(process, session_id, request)

        def moved_on_upload(fs, content, path):
            upload(fs, content, path)
            if path != _ENTRYPOINT_COMMAND_ID_FILE or content == b"pending":
                return
            # The claim stood and the command is in, its id kept. Then a retry
            # replaces the attempt, its claim is taken back, or it ends.
            job = seen["job"]
            if moved_on == "replaced":
                _move_to_a_later_attempt(job)
            if state != HostedHarnessAttempt.State.RUNNING:
                HostedHarnessAttempt.no_workspace_objects.filter(job=job).update(
                    state=state
                )

        monkeypatch.setattr(_Process, "execute_session_command", counted)
        monkeypatch.setattr(_SeedFilesystem, "upload_file", moved_on_upload)

        _gateway, attempt, events = launch(
            seed=seed, accepted_on=1, before=lambda job: seen.update(job=job)
        )

        # Submitted once, then the launch stops: the seed wait never polls for the
        # mark, and a build with no seed is never asked to build.
        assert seen["submitted"] == 1
        assert events == []
        attempt.refresh_from_db()
        assert attempt.state == state
        assert attempt.terminal_failure is None
        assert "build_start" not in (attempt.sandbox_runtime or {})
        if seed is not None:
            # The dispatch is left as it was kept before the claim, undecided.
            assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "waiting"
        job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
        assert job.failure is None

    @pytest.mark.parametrize("step", ["take", "send"])
    def test_an_attempt_a_retry_replaced_is_never_asked_to_build(
        self, launch, monkeypatch, step
    ):
        asked = []

        def build(_job, _attempt, endpoint_base_url, **_kwargs):
            asked.append(endpoint_base_url)
            if len(asked) == 1:
                raise _WorkerStopped

        if step == "take":
            _gateway, job, attempt = self._stopped_in_the_wait(
                launch,
                accepted_on=2,
                before=lambda _job: monkeypatch.setattr(
                    f"{GATEWAY}._ask_harness_to_build", build
                ),
            )
        else:
            _gateway, job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        # Still running, as a resumed launch's write left it, but no longer current.
        _move_to_a_later_attempt(job)
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING

        if step == "take":
            assert not _take_seed_dispatch(attempt, ask=True)
            assert asked == []
        else:
            _send_owed_build(job, attempt, BASE_URL, fail_unsent=True)
            assert asked == [BASE_URL]

        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None

    @pytest.mark.parametrize("meanwhile", ["nothing", "sent-by-a-poll", "canceled"])
    def test_a_send_that_fails_in_the_launch_is_left_to_the_poll(
        self, launch, monkeypatch, meanwhile
    ):
        from simulate.services import hosted_harness_gateway as gateway_module

        self._sent_for_real(monkeypatch)
        asked = []

        def build(job, attempt, endpoint_base_url, **kwargs):
            asked.append(endpoint_base_url)
            if len(asked) == 1:
                # A transient database error: the send's write rolls back.
                raise DatabaseError("connection reset")
            _ask_harness_to_build(job, attempt, endpoint_base_url, **kwargs)

        settle = gateway_module._settle_seed_wait

        def settle_then_meanwhile(job, attempt, *args, **kwargs):
            try:
                settle(job, attempt, *args, **kwargs)
            except DatabaseError:
                # Committed by another worker after the rollback, before the
                # launch's own handler reads the attempt again.
                if meanwhile == "sent-by-a-poll":
                    _send_owed_build(job, attempt, BASE_URL, fail_unsent=True)
                elif meanwhile == "canceled":
                    request_cancellation(job, USER_CANCELED)
                raise

        def before(_job):
            # Set after the fixture's own stand-in, which it replaces.
            monkeypatch.setattr(f"{GATEWAY}._ask_harness_to_build", build)
            monkeypatch.setattr(f"{GATEWAY}._settle_seed_wait", settle_then_meanwhile)

        gateway, attempt, _events = launch(accepted_on=1, before=before)

        # Not ended by the launch: still running, with no failure over it.
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert attempt.terminal_failure is None
        assert attempt.terminal_stage is None
        if meanwhile == "sent-by-a-poll":
            assert "seed_dispatch" not in attempt.sandbox_runtime
            assert self._build_requests(attempt).count() == 1
            return
        assert attempt.sandbox_runtime["seed_dispatch"]["state"] == "ask_owed"
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None

        attempt.refresh_from_db()
        assert "seed_dispatch" not in attempt.sandbox_runtime
        assert attempt.terminal_failure is None
        # Sent once by the poll; after a cancel, dropped.
        expected = 0 if meanwhile == "canceled" else 1
        assert self._build_requests(attempt).count() == expected

    def test_the_revision_is_read_before_the_request_takes_its_locks(
        self, launch, monkeypatch
    ):
        self._sent_for_real(monkeypatch)
        _asked, build = self._stops_at_the_first_send()
        gateway, _job, attempt = self._owed_after_a_stop(launch, monkeypatch, build)
        order = []

        def revision(_job):
            order.append("revision")
            return "revision-read-first"

        def lock(current):
            order.append("lock")
            return _lock_job_and_attempt(current)

        monkeypatch.setattr(f"{CONVERSATION}.environment_authoring_revision", revision)
        monkeypatch.setattr(f"{GATEWAY}._lock_job_and_attempt", lock)
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None

        assert order == ["revision", "lock"]
        [message] = self._build_requests(attempt)
        assert message.payload["_environment_revision"] == "revision-read-first"

    @pytest.mark.parametrize(
        "error",
        [SandboxProviderError("rate limited", status_code=429), ValueError("empty")],
        ids=["rate-limited", "undecodable-command-id"],
    )
    def test_a_first_lookup_that_fails_still_times_out_at_the_limit(
        self, launch, monkeypatch, error
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        files = gateway.client.sandbox.fs
        _recorded_cleanup(gateway, monkeypatch)

        def inspect(_current):
            raise error

        monkeypatch.setattr(gateway, "inspect", inspect)
        grace = _SEED_UNKNOWN_GRACE_SECONDS
        # Inside the grace past the hold's end, nothing is decided.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=grace - 60))
        if isinstance(error, SandboxProviderError):
            assert gateway.reconcile_completed(attempt) is None
        else:
            with pytest.raises(ValueError):
                gateway.reconcile_completed(attempt)
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)

        # Past it, the wait times out without the sandbox, whatever the heartbeat.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=grace + 1))
        ended = gateway.reconcile_completed(attempt)

        assert files.events == [("poll", 1)]
        attempt.refresh_from_db()
        assert not seed_decision_pending(attempt)
        assert attempt.terminal_failure["code"] == "seed_not_accepted_in_time"
        assert attempt.terminal_failure["details"] == {
            "build_start": _snapshot("timed_out"),
            "probe": "unknown",
            "set_by": "platform",
        }
        if isinstance(error, SandboxProviderError):
            # Inside the provider's own grace: ended once the provider answers.
            assert ended is None
        else:
            assert ended.state == HostedHarnessJob.State.FAILED
            assert ended.failure["code"] == "seed_not_accepted_in_time"

    def test_a_late_check_writes_nothing_over_the_recorded_build_start(self, launch):
        _gateway, attempt, events = launch(accepted_on=1)
        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["build_start"] == _snapshot("accepted")

        # A check that ended later, and lost the dispatch to the first.
        _settle_seed_wait(attempt.job, attempt, None, {}, "timed_out", None, BASE_URL)

        attempt.refresh_from_db()
        assert attempt.sandbox_runtime["build_start"] == _snapshot("accepted")
        assert attempt.terminal_failure is None
        assert events == [("poll", 1), "build"]

    def test_a_receipt_read_as_unreadable_is_named_when_a_later_poll_times_out(
        self, launch, monkeypatch
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        files = gateway.client.sandbox.fs
        self._polled_while_running(gateway, monkeypatch)
        files.receipt = b'{"seed": "us'

        # Inside the hold, the receipt read as unreadable decides nothing.
        assert gateway.reconcile_completed(attempt) is None
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)

        # The poll past the grace cannot read the receipt at all, and times out.
        files.receipt_errors = 1
        _hold_chat(
            attempt,
            timezone.now() - timedelta(seconds=_SEED_UNKNOWN_GRACE_SECONDS + 1),
        )
        ended = gateway.reconcile_completed(attempt)

        assert ended.state == HostedHarnessJob.State.FAILED
        attempt.refresh_from_db()
        assert attempt.terminal_failure["details"] == {
            "build_start": _snapshot("timed_out"),
            "last_receipt": "receipt_unreadable",
            "probe": "unknown",
            "set_by": "platform",
        }
        assert "seed_last_receipt" not in attempt.sandbox_runtime

    def test_cleanup_keeps_a_cancel_accepted_while_a_poll_failed_the_attempt(
        self, launch
    ):
        _gateway, job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        request_cancellation(job, USER_CANCELED)
        # A poll that saw the guest exit records its failure before the cancel's
        # own write reaches the attempt.
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            terminal_stage="failed",
            terminal_failure={"code": "guest_crashed", "domain": "infrastructure"},
            state=HostedHarnessAttempt.State.FAILED,
        )

        ended = record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=True,
            retry_pending=True,
            details={"provider": "test"},
        )

        assert ended.state == HostedHarnessJob.State.CANCELED
        assert ended.failure is None
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.CANCELED
        assert attempt.terminal_stage == "canceled"
        assert attempt.terminal_reason == USER_CANCELED
        assert attempt.terminal_failure is None

    def test_a_cancel_after_the_decision_stops_the_request_and_its_failure(
        self, launch, monkeypatch
    ):
        asked = []

        def build(_job, _attempt, endpoint_base_url, **_kwargs):
            asked.append(endpoint_base_url)
            # Asked for, it would fail the attempt.
            raise HostedHarnessError(
                "conversation_closed", "This conversation is closed."
            )

        def take_then_cancel(attempt, **kwargs):
            taken = _take_seed_dispatch(attempt, **kwargs)
            # The cancel commits once the request is owed, before it is sent.
            HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
                cancel_requested_at=timezone.now()
            )
            return taken

        gateway, _job, attempt = self._stopped_in_the_wait(
            launch,
            accepted_on=2,
            before=lambda _job: monkeypatch.setattr(
                f"{GATEWAY}._ask_harness_to_build", build
            ),
        )
        monkeypatch.setattr(f"{GATEWAY}._take_seed_dispatch", take_then_cancel)
        self._polled_while_running(gateway, monkeypatch)

        assert gateway.reconcile_completed(attempt) is None

        assert asked == []
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert "seed_dispatch" not in attempt.sandbox_runtime
        # Chat stays out a little longer, until the cancel ends the attempt.
        assert chat_held(attempt)

    def test_the_hold_comes_before_the_claim_and_is_renewed_after_the_submission(
        self, launch, monkeypatch
    ):
        holds = []
        seen = {}

        def hold(attempt, until, **kwargs):
            state = HostedHarnessAttempt.no_workspace_objects.get(id=attempt.id).state
            submitted = hasattr(seen["process"], "session_request")
            holds.append((kwargs, state, submitted))
            if len(holds) == 2:
                # The worker stops as the hold is renewed after the submission.
                raise _WorkerStopped
            _hold_chat(attempt, until, **kwargs)

        monkeypatch.setattr(f"{GATEWAY}._hold_chat", hold)
        process_init = _SeedProcess.__init__

        def keep_process(process, fs):
            process_init(process, fs)
            seen["process"] = process

        monkeypatch.setattr(_SeedProcess, "__init__", keep_process)

        with pytest.raises(_WorkerStopped):
            launch(before=lambda job: seen.update(job=job))

        # The dispatch and its hold are kept before the claim marks the attempt
        # running, so chat never starts in it first; the hold is renewed only once
        # the command is submitted, under the claim.
        states = HostedHarnessAttempt.State
        assert holds == [
            ({"dispatch_to": BASE_URL}, states.PROVISIONING, False),
            ({}, states.RUNNING, True),
        ]
        attempt = HostedHarnessAttempt.no_workspace_objects.get(job=seen["job"])
        assert seed_decision_pending(attempt)

    def test_a_sandbox_that_cannot_be_looked_up_times_out_after_the_grace(
        self, launch, monkeypatch
    ):
        gateway, _job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        files = gateway.client.sandbox.fs
        self._polled_while_running(gateway, monkeypatch)

        def unreachable(*_args, **_kwargs):
            raise SandboxProviderError("rate limited", status_code=429)

        monkeypatch.setattr(gateway.client, "get", unreachable)
        grace = _SEED_UNKNOWN_GRACE_SECONDS
        # Inside the grace past the hold's end, a poll that cannot reach the sandbox
        # decides nothing.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=grace - 60))

        assert gateway.reconcile_completed(attempt) is None

        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert seed_decision_pending(attempt)

        # Past it, the poll times the wait out without the sandbox.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=grace + 1))
        ended = gateway.reconcile_completed(attempt)

        assert files.events == [("poll", 1)]
        assert ended.state == HostedHarnessJob.State.FAILED
        assert (ended.failure["code"], ended.failure["retryable"]) == (
            "seed_not_accepted_in_time",
            True,
        )
        attempt.refresh_from_db()
        assert attempt.terminal_failure["details"] == {
            "build_start": _snapshot("timed_out"),
            "probe": "unknown",
            "set_by": "platform",
        }
        assert not seed_decision_pending(attempt)

    @pytest.mark.parametrize("ending", ["refused", "exited"])
    def test_a_poll_that_sees_the_command_end_keeps_chat_out_until_it_is_ended(
        self, launch, monkeypatch, ending
    ):
        started = _chat_starts(monkeypatch)
        gateway, job, attempt = self._stopped_in_the_wait(launch, accepted_on=None)
        if ending == "refused":
            gateway.client.sandbox.fs.refused = True
        else:
            gateway.client.sandbox.process.command_exit_code = 78
        self._polled_while_running(gateway, monkeypatch)
        # A poll after the hold's own end.
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))

        assert gateway.reconcile_completed(attempt) is None

        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert not seed_decision_pending(attempt)
        # Held again for the margin from now, for the next poll to end it.
        assert chat_held(attempt)
        assert not chat_held(attempt, now=timezone.now() + timedelta(seconds=31))
        assert _ensure_chat(gateway, job) is None
        # Past that hold too, its terminal stage keeps chat out.
        assert attempt.terminal_stage == "failed"
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        assert _ensure_chat(gateway, job) is None
        assert started == []

    def test_chat_stays_out_of_the_sandbox_until_the_mark(self, launch, monkeypatch):
        started = _chat_starts(monkeypatch)
        during = []

        def queue_before(job):
            enqueue_message(
                job,
                content="Make it friendlier",
                client_request_id="person-before",
                expected_revision="",
            )

        def on_poll(gateway, job, polls):
            if polls == 1:
                enqueue_message(
                    job,
                    content="And shorter",
                    client_request_id="person-during",
                    expected_revision="",
                )
            current = HostedHarnessAttempt.no_workspace_objects.get(job=job)
            # The hold's own end is the bound and its margin; past it, the dispatch
            # still waiting for its decision keeps chat out.
            assert not chat_held(current, now=timezone.now() + timedelta(seconds=91))
            assert seed_decision_pending(current)
            during.append((polls, chat_held(current), _ensure_chat(gateway, job)))

        gateway, attempt, events = launch(
            accepted_on=3, before=queue_before, on_poll=on_poll
        )

        # Every chat start asked for during the wait, the mark's own poll included,
        # left the messages queued and started nothing in the sandbox.
        assert during == [(1, True, None), (2, True, None), (3, True, None)]
        assert started == []
        assert events == [("poll", 1), ("poll", 2), ("poll", 3), "build"]
        queued = HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job=attempt.job,
            client_request_id__in=["person-before", "person-during"],
        )
        assert sorted(message.state for message in queued) == [
            HostedHarnessConversationMessage.State.QUEUED,
            HostedHarnessConversationMessage.State.QUEUED,
        ]
        attempt.refresh_from_db()
        assert not chat_held(attempt)
        assert _ensure_chat(gateway, attempt.job) == "started"
        assert started == [attempt.id]

    def test_a_hold_with_its_dispatch_decided_runs_out(self, launch, monkeypatch):
        started = _chat_starts(monkeypatch)
        gateway, attempt, _events = launch()

        assert not seed_decision_pending(attempt)
        _hold_chat(attempt, timezone.now() + timedelta(seconds=60))
        assert _ensure_chat(gateway, attempt.job) is None
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        assert _ensure_chat(gateway, attempt.job) == "started"
        assert started == [attempt.id]

    @pytest.mark.parametrize(
        "body",
        [
            b'{"seed": "us',
            b"",
            b'{"seed": "the live agent"}',
            b"x" * 5000,
            USED_PAST_THE_CAP,
        ],
        ids=[
            "truncated",
            "empty",
            "unknown-outcome",
            "over-the-cap",
            "used-past-the-cap",
        ],
    )
    def test_a_receipt_that_cannot_be_read_yet_decides_nothing(self, launch, body):
        # Read while it is being written, it is asked again; the mark then decides.
        # A receipt past the cap is never taken as used, whatever its first bytes say.
        _gateway, attempt, events = launch(accepted_on=3, receipt=body)

        assert events == [("poll", 1), ("poll", 2), ("poll", 3), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None

    @pytest.mark.parametrize(
        "receipt",
        [{"seed": "used", "differs": []}, USED_AT_THE_CAP],
        ids=["used", "used-at-the-cap"],
    )
    def test_a_builder_that_already_used_the_reading_is_asked_to_build(
        self, launch, receipt
    ):
        _gateway, attempt, events = launch(accepted_on=None, receipt=receipt)

        assert events == [("poll", 1), "build"]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None

    @pytest.mark.parametrize(
        ("seed", "differs"), [("not_accepted", []), ("mismatch", ["version"])]
    )
    def test_a_builder_that_decided_against_the_reading_is_not_asked_to_build(
        self, launch, monkeypatch, seed, differs
    ):
        started = _chat_starts(monkeypatch)
        gateway, attempt, events = launch(
            accepted_on=None, receipt={"seed": seed, "differs": differs}
        )

        # The outcome is recorded at once, with the builder's receipt.
        assert events == [("poll", 1)]
        attempt.refresh_from_db()
        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert attempt.terminal_failure["code"] == "approved_design_not_used"
        assert attempt.terminal_failure["retryable"] is True
        assert attempt.terminal_failure["details"] == {
            "seed_outcome": seed,
            "seed_differs": differs,
            "build_start": _snapshot("decided_other"),
            "set_by": "platform",
        }
        assert not chat_held(attempt)
        assert _ensure_chat(gateway, attempt.job) is None
        assert started == []

    def test_a_builder_that_decided_against_the_reading_ends_the_build(
        self, launch, monkeypatch
    ):
        gateway, attempt, _events = launch(
            accepted_on=None, receipt={"seed": "not_accepted", "differs": []}
        )
        _recorded_cleanup(gateway, monkeypatch)
        monkeypatch.setattr(
            gateway, "inspect", lambda _current: {"exit_code": None, "logs": ""}
        )

        job = gateway.reconcile_completed(attempt)

        assert job.state == HostedHarnessJob.State.FAILED
        assert (job.failure["code"], job.failure["retryable"]) == (
            "approved_design_not_used",
            True,
        )

    @pytest.mark.parametrize(
        "loss", [{"lost": True}, {"disappeared": True}], ids=["sandbox", "command"]
    )
    def test_a_lost_sandbox_or_command_ends_the_wait_without_a_build(
        self, launch, monkeypatch, loss
    ):
        started = _chat_starts(monkeypatch)
        gateway, attempt, events = launch(accepted_on=None, **loss)

        # The poll records the loss; the wait neither asks to build nor times out.
        assert events == [("poll", 1)]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        # The hold is kept, not let go, and runs out on its own end time.
        assert chat_held(attempt)
        assert not chat_held(attempt, now=timezone.now() + timedelta(seconds=91))
        assert attempt.sandbox_runtime["build_start"]["wait_outcome"] == "ended"
        # Past it, the terminal stage still keeps chat out.
        assert attempt.terminal_stage == "failed"
        _hold_chat(attempt, timezone.now() - timedelta(seconds=1))
        assert _ensure_chat(gateway, attempt.job) is None
        assert started == []

    @pytest.mark.parametrize(
        ("present", "snapshot"),
        [
            ((), _snapshot("accepted")),
            (
                (WORKSPACE_CONTRACT, WORKSPACE_WORLD),
                _snapshot("accepted", contract=True, world=True),
            ),
            ((WORKSPACE_COMPOSITION,), _snapshot("accepted", composition=True)),
        ],
        ids=["empty", "contract-and-world", "composition"],
    )
    def test_the_build_start_is_recorded_before_the_build_is_asked_for(
        self, launch, monkeypatch, present, snapshot
    ):
        recorded = []

        def build(_job, attempt, _url, **_kwargs):
            current = HostedHarnessAttempt.no_workspace_objects.get(id=attempt.id)
            recorded.append(current.sandbox_runtime.get("build_start"))

        _gateway, attempt, events = launch(
            accepted_on=2,
            present=present,
            # Set after the fixture's own stand-in, which it replaces.
            before=lambda _job: monkeypatch.setattr(
                f"{GATEWAY}._ask_harness_to_build", build
            ),
        )

        # Taken without reading the mark again.
        assert events == [("poll", 1), ("poll", 2)]
        assert recorded == [snapshot]
        attempt.refresh_from_db()
        assert attempt.terminal_failure is None
        assert attempt.sandbox_runtime["build_start"] == snapshot

    @pytest.mark.parametrize(
        ("ending", "code", "snapshot"),
        [
            (
                {"wait": 10, "ticking": True},
                "seed_not_accepted_in_time",
                _snapshot("timed_out", contract=True, world=True, composition=True),
            ),
            (
                {"receipt": {"seed": "mismatch", "differs": ["version"]}},
                "approved_design_not_used",
                _snapshot("decided_other", contract=True, world=True, composition=True),
            ),
        ],
        ids=["timed-out", "decided-other"],
    )
    def test_both_failures_carry_the_build_start_and_nothing_of_the_files(
        self, launch, ending, code, snapshot
    ):
        _gateway, attempt, _events = launch(
            accepted_on=None, present=WORKSPACE_FILES, **ending
        )

        attempt.refresh_from_db()
        assert attempt.terminal_failure["code"] == code
        assert attempt.terminal_failure["details"]["build_start"] == snapshot
        assert attempt.sandbox_runtime["build_start"] == snapshot
        recorded = json.dumps([attempt.terminal_failure, attempt.sandbox_runtime])
        assert "the live agent" not in recorded

        def leaves(value):
            if isinstance(value, dict):
                return [leaf for item in value.values() for leaf in leaves(item)]
            return [value]

        # Booleans and the wait's outcome, nothing else.
        assert all(
            isinstance(leaf, bool) or leaf == snapshot["wait_outcome"]
            for leaf in leaves(attempt.sandbox_runtime["build_start"])
        )

    def test_a_missing_file_reported_as_not_found_is_waited_on(self, launch):
        _gateway, _attempt, events = launch(accepted_on=3, not_found=True)

        assert events == [("poll", 1), ("poll", 2), ("poll", 3), "build"]


def _ticking_time():
    """A clock that moves on a second at each reading, and a sleep that takes none."""
    clock = SimpleNamespace(now=1000.0)

    def monotonic():
        clock.now += 1
        return clock.now

    return SimpleNamespace(monotonic=monotonic, sleep=lambda _seconds: None)


def _chat_starts(monkeypatch):
    started = []

    def start(_gateway, **kwargs):
        started.append(kwargs["attempt"].id)
        return "started"

    monkeypatch.setattr(HostedHarnessGateway, "_start_chat_in_sandbox", start)
    return started


def _ensure_chat(gateway, job):
    current = HostedHarnessJob.no_workspace_objects.get(id=job.id)
    return gateway.ensure_conversation_runtime(
        current,
        conversation=HostedHarnessConversation.no_workspace_objects.get(job=current),
        endpoint_base_url=BASE_URL,
    )


def _move_to_a_later_attempt(job):
    """The job's current attempt number moved past the attempt it has, as registering
    a retry moves it."""
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        current_attempt_number=F("current_attempt_number") + 1
    )


class _SlowSandbox:
    """Every provider call takes all the time it is given and learns nothing. A command
    poll makes up to three calls, as E2B's does, so it takes three times what it is given."""

    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.fs = self
        self.process = self

    def _spend(self, what, timeout):
        self.calls.append((what, timeout, self.clock.now))
        self.clock.now += timeout
        raise TimeoutError(what)

    def download_file(self, path, timeout=None):
        self._spend(path, timeout)

    def exec(self, command, timeout=None, **_kwargs):
        self._spend(command, timeout)

    def get_session_command(self, _session_id, command_id, request_timeout=None):
        self._spend(command_id, 3 * request_timeout)


class _PartialReceiptSandbox:
    """No mark, no refusal and a command still running, while the builder's receipt
    is only ever read part-written; each call takes one second."""

    def __init__(self, clock, receipt):
        self.clock = clock
        self.receipt = receipt
        self.receipt_reads = 0
        self.fs = self
        self.process = self

    def _download(self, path):
        if path == SEED_RESULT:
            self.receipt_reads += 1
            return self.receipt
        raise FileNotFoundError(path)

    def exec(self, command, timeout=None, **_kwargs):
        self.clock.now += 1
        if " head -c " in command:
            # The receipt, read capped with head.
            return _head_read(command, self._download)
        # The existence probe: neither the mark nor the refusal is there.
        return SimpleNamespace(exit_code=1, result="futureagi-path-absent\n")

    def get_session_command(self, _session_id, _command_id, request_timeout=None):
        self.clock.now += 1
        return SimpleNamespace(exit_code=None)


@pytest.mark.parametrize(
    "receipt",
    [b'{"seed": "not_acc', b"{}"],
    ids=["partial", "unreadable"],
)
def test_a_receipt_never_read_whole_waits_for_the_bound(monkeypatch, receipt):
    """A receipt read only part-written is not a decision: the wait asks again until
    its bound, never 'decided other'. A receipt that is there but cannot be read is
    known, so the wait times out at its bound, keeping the receipt it could not read."""
    clock = SimpleNamespace(now=1000.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        f"{GATEWAY}.time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    )
    monkeypatch.setattr(f"{GATEWAY}._SEED_ACCEPT_WAIT_SECONDS", 20)
    monkeypatch.setattr(f"{GATEWAY}._SEED_ACCEPT_POLL_SECONDS", 0.5)
    sandbox = _PartialReceiptSandbox(clock, receipt)

    assert _await_seed_accepted(sandbox, "command-1") == (
        "timed_out",
        {"seed_outcome": "receipt_unreadable", "seed_differs": []},
    )
    assert sandbox.receipt_reads >= 2
    assert clock.now <= 1000.0 + 20


@pytest.mark.parametrize("bound", [60, 25, 48])
def test_the_wait_for_the_mark_never_runs_past_its_bound(monkeypatch, bound):
    """At 25 seconds the command poll comes with 10 left: given all 10 for each of its
    three calls, it would end 20 seconds past the bound. At 48 seconds the second pass
    reaches the command poll with 2 left: running under 3 would end past the bound.
    No probe ever answers, so the wait ends as unknown, never as timed out."""
    clock = SimpleNamespace(now=1000.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        f"{GATEWAY}.time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    )
    monkeypatch.setattr(f"{GATEWAY}._SEED_ACCEPT_WAIT_SECONDS", bound)
    monkeypatch.setattr(f"{GATEWAY}._SEED_ACCEPT_POLL_SECONDS", 0.5)
    sandbox = _SlowSandbox(clock)

    assert _await_seed_accepted(sandbox, "command-1") == ("unknown", None)

    end = 1000.0 + bound
    assert clock.now <= end
    assert len(sandbox.calls) >= 4
    assert any(what == "command-1" for what, _timeout, _at in sandbox.calls)
    for _what, timeout, at in sandbox.calls:
        assert timeout >= 1
        assert at + timeout <= end


class _ProbeOnly:
    """A sandbox whose files are never read: only the existence probe answers."""

    def __init__(self, answer):
        self.answer = answer
        self.commands = []
        self.fs = self
        self.process = self

    def download_file(self, path, timeout=None):
        raise AssertionError("an existence probe never reads the file")

    download_file_stream = download_file

    def exec(self, command, timeout=None, **_kwargs):
        self.commands.append((command, timeout))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (SimpleNamespace(exit_code=0, result=""), True),
        (SimpleNamespace(exit_code=1, result="futureagi-path-absent\n"), False),
        # E2B reports exit 1 for a command whose exit code it could not read.
        (SimpleNamespace(exit_code=1, result=""), None),
        (SimpleNamespace(exit_code=124, result=""), None),
        # Something other than a regular file is at the path.
        (SimpleNamespace(exit_code=2, result=""), None),
        (SandboxProviderError("toolbox unavailable", status_code=502), None),
    ],
    ids=[
        "present",
        "absent",
        "exit-1-alone",
        "other-exit",
        "not-a-file",
        "probe-failed",
    ],
)
def test_an_existence_probe_reads_no_file_and_never_takes_unknown_for_absent(
    answer, expected
):
    path = "/work/authoring/it's here.json"
    sandbox = _ProbeOnly(answer)

    assert _sandbox_has_file(sandbox, path, 5) is expected
    [(command, timeout)] = sandbox.commands
    assert shlex.split(_strip_system_path(command))[:3] == ["test", "-f", path]
    assert timeout == 5


class _HeadOnly:
    """A sandbox whose receipt is read with head and never downloaded, whole or as a
    stream; ``answer`` is what the read command returns, or the error it raises."""

    def __init__(self, answer):
        self.answer = answer
        self.commands = []
        self.fs = SimpleNamespace(
            download_file=self.download_file,
            download_file_stream=self.download_file,
        )
        self.process = self

    def download_file(self, path, timeout=None):
        # Not an Exception, so the read's own error handling cannot hide it.
        raise _CallbackFailed("a receipt is never downloaded")

    def exec(self, command, timeout=None, **_kwargs):
        self.commands.append((command, timeout))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (
            SimpleNamespace(exit_code=0, result=_counted(USED_RECEIPT)),
            (True, {"seed_outcome": "used", "seed_differs": []}),
        ),
        (
            SimpleNamespace(exit_code=1, result="futureagi-path-absent\n"),
            (False, None),
        ),
        # Exit 1 without the absence line is not taken for a missing file.
        (SimpleNamespace(exit_code=1, result=""), (None, None)),
        (SimpleNamespace(exit_code=124, result=""), (None, None)),
        (SandboxProviderError("toolbox unavailable", status_code=502), (None, None)),
        # A provider that reports standard output apart: only that is taken, never
        # what its result adds from standard error.
        (
            SimpleNamespace(
                exit_code=0,
                result=_counted(USED_RECEIPT) + "\nhead: a warning",
                stdout=_counted(USED_RECEIPT),
            ),
            (True, {"seed_outcome": "used", "seed_differs": []}),
        ),
        (
            SimpleNamespace(
                exit_code=1,
                result="futureagi-path-absent\nsh: a warning",
                stdout="futureagi-path-absent\n",
            ),
            (False, None),
        ),
        # Empty standard output is what was read, and the result is not used for it:
        # with no byte count, what was read is not known.
        (
            SimpleNamespace(exit_code=0, result=_counted(USED_RECEIPT), stdout=""),
            (None, None),
        ),
        # The sandbox counted more than the cap: the receipt cannot be read, however
        # short the text that came back.
        (
            SimpleNamespace(exit_code=0, result=f"4097\n{USED_RECEIPT.decode()}"),
            (True, {"seed_outcome": "receipt_unreadable", "seed_differs": []}),
        ),
        # A first line that is not a byte count, or none at all: not known.
        (
            SimpleNamespace(exit_code=0, result=f"31x\n{USED_RECEIPT.decode()}"),
            (None, None),
        ),
        (SimpleNamespace(exit_code=0, result=USED_RECEIPT.decode()), (None, None)),
        # The cut printed as it is, not in base64: not known.
        (
            SimpleNamespace(exit_code=0, result=f"31\n{USED_RECEIPT.decode()}"),
            (None, None),
        ),
        # Text that decodes to fewer bytes than the sandbox counted, as when a
        # provider drops the last lines of the output: not known.
        (
            SimpleNamespace(
                exit_code=0, result="4096\n" + base64.b64encode(USED_RECEIPT).decode()
            ),
            (None, None),
        ),
        # A sandbox without base64: the read exits 2 after the count, not known.
        (SimpleNamespace(exit_code=2, result="31\n"), (None, None)),
    ],
    ids=[
        "read",
        "missing",
        "exit-1-alone",
        "other-exit",
        "read-failed",
        "stdout-apart",
        "missing-stdout-apart",
        "empty-stdout",
        "counted-past-the-cap",
        "count-not-a-number",
        "no-count",
        "not-encoded",
        "shorter-than-counted",
        "no-encoder",
    ],
)
def test_a_receipt_is_read_capped_with_head_on_every_provider(answer, expected):
    sandbox = _HeadOnly(answer)

    assert _seed_receipt_read(sandbox, 5) == expected
    [(command, timeout)] = sandbox.commands
    words = shlex.split(_strip_system_path(command))
    assert words[:3] == ["test", "-f", SEED_RESULT]
    assert words[words.index("head") :][:4] == ["head", "-c", "4097", SEED_RESULT]
    # The same cut is counted in the sandbox, and the count printed first, then the
    # cut in base64.
    assert f'head -c 4097 {SEED_RESULT} >"$t" 2>/dev/null; s=$?;' in command
    assert 'n=$(wc -c <"$t") || { rm -f "$t"; exit 2; };' in command
    assert 'if [ "$n" -le 4096 ]; then base64 <"$t"; b=$?; fi;' in command
    assert timeout == 5


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (SandboxNotFoundError("not found", status_code=404), (False, None)),
        (SandboxFileNotFoundError("not found"), (False, None)),
        (FileNotFoundError(SEED_RESULT), (False, None)),
        (SandboxProviderError("toolbox unavailable", status_code=502), (None, None)),
        (TimeoutError(SEED_RESULT), (None, None)),
    ],
    ids=["daytona-missing", "e2b-missing", "missing", "provider-error", "timeout"],
)
def test_a_receipt_read_counts_as_absent_only_when_not_found(error, expected):
    assert _seed_receipt_read(_HeadOnly(error), 5) == expected


class _Shell:
    """A sandbox whose commands run in a local POSIX shell, as the sandbox's own
    shell would run them, and whose files are never downloaded; keeps what each
    command printed."""

    def __init__(self):
        self.printed = []
        self.exits = []
        self.fs = SimpleNamespace(
            download_file=self.download_file,
            download_file_stream=self.download_file,
        )
        self.process = self

    def download_file(self, path, timeout=None):
        # Not an Exception, so the read's own error handling cannot hide it.
        raise _CallbackFailed("a file is probed or read with head, never downloaded")

    def exec(self, command, timeout=None, **_kwargs):
        done = subprocess.run(
            ["sh", "-c", command], capture_output=True, timeout=timeout, check=False
        )
        self.printed.append(done.stdout)
        self.exits.append(done.returncode)
        return SimpleNamespace(exit_code=done.returncode, result=done.stdout.decode())


def _laid_out(root, layout):
    """The path the probe asks about under ``root``, with ``layout`` at it."""
    parent = root / "generic-harness"
    path = parent / "it's here.json"
    if layout == "file-parent":
        # A regular file where a folder on the path would be: no user can tell what
        # is at the path from it.
        parent.write_bytes(b"{}")
    elif layout != "missing-parent":
        parent.mkdir()
    if layout == "file":
        path.write_bytes(b"{}")
    elif layout == "directory":
        path.mkdir()
    elif layout == "dangling-link":
        path.symlink_to(root / "gone")
    return path


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ("file", True),
        ("missing", False),
        # The builder's own folder is made with the first file it writes there.
        ("missing-parent", False),
        ("directory", None),
        ("dangling-link", None),
        # Not known for any user, root included.
        ("file-parent", None),
    ],
)
def test_the_existence_probe_tells_a_file_from_absence_and_from_anything_else(
    tmp_path, layout, expected
):
    path = _laid_out(tmp_path, layout)

    assert _sandbox_has_file(_Shell(), str(path), 5) is expected


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
def test_a_directory_that_cannot_be_searched_is_not_taken_for_absence(tmp_path):
    parent = tmp_path / "authoring"
    parent.mkdir()
    parent.chmod(0o600)
    try:
        assert _sandbox_has_file(_Shell(), str(parent / "mark"), 5) is None
    finally:
        parent.chmod(0o700)


@pytest.mark.parametrize("error", ["Input/output error", "Stale file handle"])
def test_a_lookup_that_fails_for_another_reason_is_not_taken_for_absence(
    tmp_path, monkeypatch, error
):
    """Under a folder that can be searched, a path whose lookup fails with anything
    but "No such file or directory" is not known, never absent."""
    path = _laid_out(tmp_path, "missing")
    monkeypatch.setattr(f"{GATEWAY}._SEED_RESULT_PATH", str(path))
    # Without the failing lookup, the same path reads as absent.
    assert _sandbox_has_file(_Shell(), str(path), 5) is False
    tools = tmp_path / "tools"
    tools.mkdir()
    ls = tools / "ls"
    ls.write_text(f'#!/bin/sh\necho "ls: cannot access $3: {error}" >&2\nexit 2\n')
    ls.chmod(0o755)
    path_with_tools = f"{tools}{os.pathsep}{os.environ['PATH']}"
    monkeypatch.setenv("PATH", path_with_tools)
    monkeypatch.setattr(f"{GUEST_FILES}._SYSTEM_PATH", f"PATH={path_with_tools}")

    assert _sandbox_has_file(_Shell(), str(path), 5) is None
    assert _seed_receipt_read(_Shell(), 5) == (None, None)


def test_a_sandbox_without_base64_reads_the_receipt_as_not_known(tmp_path, monkeypatch):
    path = tmp_path / "seed-result.json"
    path.write_bytes(USED_RECEIPT)
    monkeypatch.setattr(f"{GATEWAY}._SEED_RESULT_PATH", str(path))
    tools = tmp_path / "tools"
    tools.mkdir()
    # Every tool the read uses, base64 left out.
    for name in ("sh", "dirname", "ls", "mktemp", "head", "wc", "rm"):
        (tools / name).symlink_to(shutil.which(name))
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setattr(f"{GUEST_FILES}._SYSTEM_PATH", f"PATH={tools}")
    sandbox = _Shell()

    assert _seed_receipt_read(sandbox, 5) == (None, None)
    # The count is printed and nothing after it: the read exits 2 for the missing
    # encoder, not 0 with a cut that fails to decode.
    assert sandbox.exits == [2]
    count, _newline, encoded = sandbox.printed[0].partition(b"\n")
    assert int(count) == len(USED_RECEIPT)
    assert encoded.strip() == b""


def test_text_past_what_the_cap_can_print_as_is_never_decoded(monkeypatch):
    decoded = []

    def b64decode(*args, **_kwargs):
        decoded.append(args)
        return USED_RECEIPT

    monkeypatch.setattr(f"{GUEST_FILES}.base64", SimpleNamespace(b64decode=b64decode))
    # Counted within the cap, followed by far more text than its cut prints as.
    answer = SimpleNamespace(exit_code=0, result=f"31\n{'A' * 100_000}")

    assert _seed_receipt_read(_HeadOnly(answer), 5) == (None, None)
    assert decoded == []


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ("file", (True, {"seed_outcome": "receipt_unreadable", "seed_differs": []})),
        ("missing", (False, None)),
        ("missing-parent", (False, None)),
        ("directory", (None, None)),
        ("dangling-link", (None, None)),
        ("file-parent", (None, None)),
    ],
)
def test_a_receipt_read_with_head_tells_absence_from_anything_else(
    tmp_path, monkeypatch, layout, expected
):
    path = _laid_out(tmp_path, layout)
    monkeypatch.setattr(f"{GATEWAY}._SEED_RESULT_PATH", str(path))

    assert _seed_receipt_read(_Shell(), 5) == expected


@pytest.mark.parametrize(
    ("body", "receipt"),
    [
        (
            b"x" * (1024 * 1024),
            {"seed_outcome": "receipt_unreadable", "seed_differs": []},
        ),
        (
            b'{"seed": "used", "differs": ["version"]}',
            {"seed_outcome": "used", "seed_differs": ["version"]},
        ),
        # A whole receipt that used the reading, padded past the cap: its first
        # bytes still parse, and it is not taken as used.
        (
            USED_PAST_THE_CAP,
            {"seed_outcome": "receipt_unreadable", "seed_differs": []},
        ),
        (USED_AT_THE_CAP, {"seed_outcome": "used", "seed_differs": []}),
    ],
    ids=["over-the-cap", "under-it", "used-past-the-cap", "used-at-the-cap"],
)
def test_a_receipt_read_never_takes_more_than_the_cap_and_one_byte(
    tmp_path, monkeypatch, body, receipt
):
    path = tmp_path / "seed-result.json"
    path.write_bytes(body)
    monkeypatch.setattr(f"{GATEWAY}._SEED_RESULT_PATH", str(path))
    sandbox = _Shell()

    assert _seed_receipt_read(sandbox, 5) == (True, receipt)
    # Cut in the sandbox: no more than the cap and one byte comes back from it, in
    # base64 after the line with its byte count.
    [output] = sandbox.printed
    count, _newline, encoded = output.partition(b"\n")
    cut = base64.b64decode(b"".join(encoded.split()), validate=True)
    if len(body) > 4096:
        assert int(count) == 4097
        assert cut == b""
    else:
        assert int(count) == len(cut) == len(body)
        assert cut == body


class _E2BShell:
    """An E2B sandbox whose commands run in a local POSIX shell, through the real
    E2BProcess.exec: standard output comes back as text, as the E2B SDK hands it over.
    Keeps the standard output of each read as E2BProcess.exec gave it back."""

    def __init__(self):
        self.commands = self
        self.returned = []
        process = E2BProcess(self, "svc-control")

        def exec_(command, **kwargs):
            read = process.exec(command, **kwargs)
            self.returned.append(read.stdout)
            return read

        self.process = SimpleNamespace(exec=exec_)

    def run(self, command, timeout=None, **_kwargs):
        done = subprocess.run(
            ["sh", "-c", command], capture_output=True, timeout=timeout, check=False
        )
        return SimpleNamespace(
            exit_code=done.returncode,
            stdout=done.stdout.decode(),
            stderr=done.stderr.decode(),
        )


@pytest.mark.parametrize(
    ("body", "receipt"),
    [
        # The cut's last byte, one past the cap, is a carriage return.
        (
            USED_AT_THE_CAP + b"\r",
            {"seed_outcome": "receipt_unreadable", "seed_differs": []},
        ),
        # Padded past the cap with CRLF pairs.
        (
            USED_RECEIPT + b"\r\n" * 3000,
            {"seed_outcome": "receipt_unreadable", "seed_differs": []},
        ),
        (USED_AT_THE_CAP, {"seed_outcome": "used", "seed_differs": []}),
        # E2B splits its output into lines, and takes these separators for line
        # breaks: inside the receipt's JSON string, a line feed would not parse.
        (USED_WITH_SEPARATORS, {"seed_outcome": "used", "seed_differs": []}),
    ],
    ids=[
        "carriage-return-at-the-cut",
        "crlf-padded",
        "used-at-the-cap",
        "used-with-separators-in-a-string",
    ],
)
def test_a_receipt_past_the_cap_is_told_by_the_sandbox_count_on_e2b(
    tmp_path, monkeypatch, body, receipt
):
    path = tmp_path / "seed-result.json"
    path.write_bytes(body)
    monkeypatch.setattr(f"{GATEWAY}._SEED_RESULT_PATH", str(path))
    sandbox = _E2BShell()

    assert _seed_receipt_read(sandbox, 5) == (True, receipt)
    [returned] = sandbox.returned
    count, _newline, encoded = returned.partition("\n")
    assert int(count) == min(len(body), 4097)
    if len(body) > 4096:
        assert encoded.strip() == ""
    else:
        # What came back through E2B's line handling decodes to the sandbox's cut,
        # byte for byte.
        assert base64.b64decode("".join(encoded.split()), validate=True) == body


@pytest.mark.parametrize(
    ("metadata", "design", "adaptation"),
    [
        ({"design": {"title": "Support line"}}, True, False),
        ({"adaptation": {"mode": "review"}}, False, True),
        (
            {"design": {"title": "Support line"}, "adaptation": {"mode": "run"}},
            True,
            True,
        ),
        ({"design": "Support line", "adaptation": None}, False, False),
    ],
    ids=["design", "adaptation", "both", "not-dicts"],
)
def test_the_build_start_names_the_job_kinds_the_dispatch_carries(
    metadata, design, adaptation
):
    """A design and an adaptation are read from the dispatch metadata, not the sandbox:
    only a dict counts."""
    files = _SeedFilesystem([], accepted_on=None, refused=False, present=())
    sandbox = SimpleNamespace(fs=files, process=_SeedProcess(files))

    snapshot = _build_start(sandbox, {"metadata": metadata}, "accepted")

    assert snapshot == _snapshot("accepted", design=design, adaptation=adaptation)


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
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])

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
        assert job.credentials_revoked_through == 1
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
        job.current_attempt_number = 1
        job.save(update_fields=["current_attempt_number"])

        with patch(AUTHORING), patch(START) as start:
            response = _retry(client, workspace, job)

        assert response.status_code == 202, response.content
        assert response.json()["resume_from"] == "start"
        start.assert_called_once()
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert job.credentials_revoked_through == 1

    @pytest.mark.parametrize("stopped", ["canceled", "failed"])
    @pytest.mark.parametrize(
        ("lookup", "status", "code"),
        [
            ({"return_value": True}, 409, "build_still_stopping"),
            (
                {"side_effect": RuntimeError("temporal down")},
                503,
                "scheduler_unavailable",
            ),
            ({"return_value": False}, 202, None),
        ],
    )
    def test_retry_waits_for_exiting_workflow_before_first_attempt(
        self,
        client,  # noqa: F811
        user,
        workspace,
        stopped,
        lookup,
        status,
        code,
    ):
        job = (
            _canceled(user, workspace, review=APPROVED)
            if stopped == "canceled"
            else _failed_build(user, workspace, APPROVED)
        )
        assert job.current_attempt_number == 0
        before = (
            job.state,
            job.current_stage,
            job.failure,
            job.terminal_at,
            job.cancel_requested_at,
            job.cancel_reason,
        )

        with (
            patch(AUTHORING),
            patch(RUNNING, **lookup) as running,
            patch(START) as start,
        ):
            response = _retry(client, workspace, job)

        assert response.status_code == status, response.content
        running.assert_called_once_with(str(job.id))
        job.refresh_from_db()
        if code is None:
            assert response.json()["resume_from"] == "start"
            start.assert_called_once()
            assert job.state == HostedHarnessJob.State.QUEUED
            return
        assert code.encode() in response.content
        start.assert_not_called()
        assert (
            job.state,
            job.current_stage,
            job.failure,
            job.terminal_at,
            job.cancel_requested_at,
            job.cancel_reason,
        ) == before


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
