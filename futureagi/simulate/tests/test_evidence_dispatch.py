"""Evidence drafting runs in a throwaway job of the import's own: its chat, memory
and checkpoints never touch the environment's chat, it holds up no Save and shows
in no list, and once its turn settles everything it held is deleted.

Real chats and checkpoints on an environment built to versions; sandboxes and the
scheduler are stand-ins.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import OperationalError, connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    AgentDefinition,
    AgentFixIssueJob,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessConversationTranscript,
    HostedHarnessJob,
)
from simulate.selectors.runs import user_environment_runs
from simulate.services import evidence_drafts
from simulate.services.agent_fix_issue import stop_issue_job
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.harness_versioning import drafts
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    delete_environment,
)
from simulate.services.hosted_harness_conversation import (
    enqueue_message,
    issue_conversation_capability,
    recover_stalled_conversations,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    rewrite_conversation_scenarios,
)
from simulate.services.hosted_sandbox import (
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
)
from simulate.tasks.evidence_drafts import forget_evidence_drafting
from simulate.tests.test_evidence_datasets import EXPECTED
from simulate.tests.test_evidence_datasets import columns as columns
from simulate.tests.test_evidence_datasets import dataset as dataset
from simulate.tests.test_evidence_datasets import rows as rows
from simulate.tests.test_evidence_drafts import (  # noqa: F401 - fixtures
    INJECTED,
    _end_turn,
    _other_edit,
    _promote,
    _save,
)
from simulate.tests.test_evidence_drafts import cases as cases
from simulate.tests.test_evidence_drafts import environment as environment
from simulate.tests.test_evidence_drafts import storage as storage
from simulate.tests.test_evidence_drafts import versioning_on as versioning_on
from simulate.tests.test_evidence_import_api import _evidence
from simulate.tests.test_harness_versioning_drafts import _lease
from simulate.tests.test_hosted_harness_channels import _payload

pytestmark = pytest.mark.django_db

BASE_URL = "https://platform.example"


@pytest.fixture(autouse=True)
def deletable(storage):
    """The fake object store, with the listing and removal forgetting needs."""
    storage.list_objects = lambda _bucket, prefix="", recursive=False: [
        SimpleNamespace(object_name=key)
        for key in list(storage.objects)
        if key.startswith(prefix)
    ]
    storage.remove_object = lambda _bucket, key: storage.objects.pop(key, None)
    return storage


@pytest.fixture
def scheduled():
    with (
        patch(
            "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
        ) as runtime,
        patch.object(forget_evidence_drafting, "apply_async") as forget_task,
    ):
        yield SimpleNamespace(runtime=runtime, forget=forget_task)


@pytest.fixture
def starting_sandbox():
    """Only the provider create and claim handoff matter to these starts."""
    module = "simulate.services.hosted_harness_gateway"
    with (
        patch(f"{module}.get_sandbox_provider") as get_provider,
        patch(f"{module}.chat_workspace_for", return_value=b"workspace"),
        patch(f"{module}.HostedSourceAcquirer.acquire", return_value=(b"", "")),
        patch(f"{module}._platform_simulator_material", return_value={}),
    ):
        provider = get_provider.return_value
        provider.runtime_name = "test"
        provider.runtime_digest = ""
        provider.max_egress_domains = None
        yield provider


def _start(cases, user):
    return evidence_drafts.start_drafting(
        cases[0].evidence_import,
        [str(case.id) for case in cases],
        endpoint_base_url=BASE_URL,
        user=user,
    )


def _cleanup_args(scheduled, case, conversation):
    scheduled.forget.assert_called_once()
    args = scheduled.forget.call_args.kwargs["args"]
    assert args == [str(case.evidence_import_id), str(conversation.job_id)]
    return args


def _command(conversation):
    return HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation=conversation, role="user", payload___origin=evidence_drafts.ORIGIN
    )


def _gone(conversation):
    job_id = conversation.job_id
    return {
        "job": HostedHarnessJob._base_manager.filter(id=job_id).exists(),
        "conversation": HostedHarnessConversation._base_manager.filter(
            id=conversation.id
        ).exists(),
        "messages": HostedHarnessConversationMessage._base_manager.filter(
            conversation_id=conversation.id
        ).exists(),
        "events": HostedHarnessConversationEvent._base_manager.filter(
            conversation_id=conversation.id
        ).exists(),
        "transcripts": HostedHarnessConversationTranscript._base_manager.filter(
            conversation_id=conversation.id
        ).exists(),
    }


def _remembered(conversation):
    """What the builder's chat memory holds, as the session store keeps it."""
    HostedHarnessConversationTranscript.no_workspace_objects.create(
        conversation=conversation,
        project_key="builder",
        provider_session_id=f"{conversation.id}-builder",
        entries=[{"role": "assistant", "content": "remember: refund twice"}],
    )


class TestStart:
    def test_drafting_runs_in_a_job_of_the_imports_own(
        self, environment, cases, user, scheduled, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            conversation = _start(cases, user)

        child = conversation.job
        assert child.environment_id == environment.id
        assert child.state == HostedHarnessJob.State.COMPLETED
        assert (
            EvidenceImport.objects.get(id=cases[0].evidence_import_id).drafting_job
            == child
        )
        command = _command(conversation)
        assert command.payload["_case_ids"] == [str(case.id) for case in cases]
        assert command.payload["from_platform"] is True
        assert command.payload["land_on_turn_complete"] is True
        assert evidence_drafts.EVIDENCE_PATH in command.content
        assert evidence_drafts.scenario_key_for(cases[0]) in command.content
        scheduled.runtime.assert_called_once_with(str(conversation.id), BASE_URL)
        # The environment's own chat holds nothing of it.
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job=environment
        ).exists()

    def test_the_turn_keeps_what_its_sandbox_composed_it_from(
        self, environment, cases, user, scheduled
    ):
        """The start is taken when the sandbox composes the suite draft over the
        default, not when the turn is queued: an edit in between (a draft that
        dropped one of two scenarios) is in it."""
        conversation = _start(cases, user)
        assert "_starting_scenarios" not in _command(conversation).payload
        _other_edit(environment, user)

        drafts.compose_workspace(environment, conversation)

        payload = _command(conversation).payload
        assert payload["_starting_scenarios"] == 1
        assert len(payload["_starting_keys"]) == 1

    def test_a_second_draft_while_one_runs_waits_for_its_batch(
        self, cases, user, scheduled
    ):
        first = _start(cases[:1], user)

        assert _start(cases[1:], user) is None

        evidence_import = EvidenceImport.objects.get(id=cases[0].evidence_import_id)
        assert evidence_import.drafting_job_id == first.job_id
        assert _command(first).payload["_case_ids"] == [str(cases[0].id)]
        assert EvidenceImportCase.objects.get(id=cases[1].id).status == "queued"

    @pytest.mark.parametrize("state", ["blocked", "discarded"])
    def test_only_waiting_cases_can_be_drafted(self, cases, user, scheduled, state):
        EvidenceImportCase.objects.filter(id=cases[0].id).update(status=state)

        with pytest.raises(HostedHarnessError) as refused:
            _start(cases, user)

        assert refused.value.code == "evidence_case_not_pending"
        assert (
            EvidenceImport.objects.get(id=cases[0].evidence_import_id).drafting_job
            is None
        )


class TestOutOfTheWay:
    def test_the_drafting_job_is_in_no_list_and_holds_up_no_save(
        self, environment, cases, user, scheduled
    ):
        conversation = _start(cases, user)

        assert conversation.job_id not in set(
            user_environment_runs(environment).values_list("id", flat=True)
        )
        assert conversation.id not in {c.id for c in drafts._conversations(environment)}
        drafts.require_chat_idle(environment)

    def test_an_ordinary_run_chat_is_still_listed_and_still_holds_up_save(
        self, environment, user, scheduled
    ):
        """The filter keys on the evidence marker, not on being a child job."""
        run, _ = create_hosted_job(
            environment.organization,
            _payload(),
            idempotency_key="ordinary-run",
            workspace=environment.workspace,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            environment=environment, state=HostedHarnessJob.State.COMPLETED
        )
        enqueue_message(run, content="hello", client_request_id="ordinary-1")

        assert run.id in set(
            user_environment_runs(environment).values_list("id", flat=True)
        )
        with pytest.raises(HostedHarnessError) as refused:
            drafts.require_chat_idle(environment)
        assert refused.value.code == "chat_working"

    def test_a_scenarios_tab_edit_never_rewrites_the_drafting_chat(
        self, environment, cases, user, scheduled, storage
    ):
        conversation = _start(cases, user)
        _save(conversation, _command(conversation), storage, [])
        rewritten = []

        def record(body, _suite):
            rewritten.append(body)

        with patch(
            "simulate.services.hosted_harness_gateway._rewritten_authoring_archive",
            side_effect=record,
        ):
            rewrite_conversation_scenarios(environment, [])

        conversation.refresh_from_db()
        assert (
            storage.objects[conversation.latest_workspace_object_key] not in rewritten
        )


class TestTheTurnCannotReachTheEnvironment:
    def test_the_capability_leaves_out_publishing_and_runs(
        self, cases, user, scheduled
    ):
        conversation = _start(cases, user)

        capability = issue_conversation_capability(
            conversation,
            endpoint_base_url=BASE_URL,
            provider_ref="sandbox-1",
            attempt=None,
            ttl_seconds=600,
        )

        endpoints = capability.document["endpoints"]
        assert not {"publish", "run_start"} & set(endpoints)
        # The sandbox client refuses a capability without these; the server
        # refuses the calls instead (test_rerun_and_adjust_are_refused).
        assert {
            "commands",
            "events",
            "workspace",
            "run_status",
            "rerun",
            "adjust",
            "session_store",
            "session_store_append",
        } <= set(endpoints)

    def test_rerun_and_adjust_are_refused_over_the_capability(
        self, cases, user, scheduled
    ):
        # The capability offers both (the sandbox client requires them); the
        # server is what refuses a drafting chat's call.
        conversation = _start(cases, user)
        capability = issue_conversation_capability(
            conversation,
            endpoint_base_url=BASE_URL,
            provider_ref="sandbox-1",
            attempt=None,
            ttl_seconds=600,
        )
        headers = {
            "HTTP_AUTHORIZATION": f"Bearer {capability.token}",
            "HTTP_X_HARNESS_CONVERSATION_FENCE": capability.fence,
        }
        base = f"/simulate/api/harness/conversations/{conversation.id}"

        adjusted = APIClient().post(
            f"{base}/adjust/",
            {
                "instruction": "Add a failed payment scenario",
                "client_request_id": "evidence-adjust-1",
            },
            format="json",
            **headers,
        )
        rerun = APIClient().post(f"{base}/rerun/", {}, format="json", **headers)

        assert (adjusted.status_code, adjusted.data["error"]) == (
            409,
            "evidence_turn_refused",
        )
        assert (rerun.status_code, rerun.data["error"]) == (
            409,
            "evidence_turn_refused",
        )

    def test_rerun_and_adjust_are_refused(self, environment, cases, user, scheduled):
        conversation = _start(cases, user)

        with pytest.raises(HostedHarnessError) as refused:
            evidence_drafts.refuse_for_drafting_job(conversation.job)

        assert refused.value.code == "evidence_turn_refused"
        evidence_drafts.refuse_for_drafting_job(environment)

    def test_only_the_drafting_chat_reads_the_evidence(
        self, environment, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        parent, _command_, _ = enqueue_message(
            environment, content="hello", client_request_id="parent-1"
        )
        found = {case.source_id: _evidence(case.source_id) for case in cases}

        with patch(
            "simulate.selectors.evidence_import.observe_evidence", return_value=found
        ):
            evidence = evidence_drafts.sandbox_evidence(conversation)

        text = evidence.decode()
        assert all(f"== case {case.id}" in text for case in cases)
        assert "jane.doe@example.com" not in text
        assert evidence_drafts.sandbox_evidence(parent) is None

    def test_an_injected_turn_leaves_nothing_in_the_environments_chat(
        self, environment, cases, user, scheduled, storage
    ):
        """The transcript told the builder to add a rule and remember it: the
        environment's own chat, memory, workspace and drafts hold none of it."""
        parent, _parent_command, _ = enqueue_message(
            environment, content="hello", client_request_id="parent-2"
        )
        parent_before = (
            parent.latest_workspace_object_key,
            HostedHarnessConversationTranscript.no_workspace_objects.filter(
                conversation=parent
            ).count(),
        )
        conversation = _start(cases, user)
        command = _command(conversation)
        _remembered(conversation)
        key, digest = _save(
            conversation,
            command,
            storage,
            [evidence_drafts.scenario_key_for(case) for case in cases],
            contract=INJECTED,
        )
        _end_turn(conversation, command)

        _promote(conversation, command, key, digest, 70)
        evidence_drafts.forget(str(cases[0].evidence_import_id))

        parent.refresh_from_db()
        assert (
            parent.latest_workspace_object_key,
            HostedHarnessConversationTranscript.no_workspace_objects.filter(
                conversation=parent
            ).count(),
        ) == parent_before
        assert drafts.open_draft(environment, "environment") is None
        assert drafts.open_draft(environment, "suite") is None
        assert {
            c.status
            for c in EvidenceImportCase.objects.filter(id__in=[c.id for c in cases])
        } == {"blocked"}


class TestSettleAndForget:
    def test_a_finished_turn_lands_then_everything_it_held_is_deleted(
        self,
        environment,
        cases,
        user,
        scheduled,
        storage,
        django_capture_on_commit_callbacks,
    ):
        conversation = _start(cases, user)
        command = _command(conversation)
        _remembered(conversation)
        _lease(conversation)
        key_one = evidence_drafts.scenario_key_for(cases[0])
        key, digest = _save(conversation, command, storage, [key_one])
        _end_turn(conversation, command)

        with django_capture_on_commit_callbacks(execute=True):
            _promote(conversation, command, key, digest, 71)
        with patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway"
        ) as gateway:
            evidence_drafts.forget(*_cleanup_args(scheduled, cases[0], conversation))

        gateway.return_value._delete_chat_sandbox.assert_called_once()
        assert not any(_gone(conversation).values())
        prefix = (
            f"harness-conversations/{conversation.organization_id}/{conversation.id}/"
        )
        assert not [k for k in storage.objects if k.startswith(prefix)]
        environment.refresh_from_db()
        checkpoints = (
            environment.payload["metadata"].get("conversation_checkpoints") or {}
        )
        assert str(conversation.id) not in checkpoints
        drafted = EvidenceImportCase.objects.get(id=cases[0].id)
        assert drafted.status == "drafted"
        assert drafted.proposal_object_key in storage.objects
        assert (
            EvidenceImport.objects.get(id=cases[0].evidence_import_id).drafting_job
            is None
        )

    def test_a_failed_turn_blocks_its_cases_and_settles(
        self, cases, user, scheduled, django_capture_on_commit_callbacks
    ):
        conversation = _start(cases, user)
        command = _command(conversation)
        lease = _lease(conversation)

        with django_capture_on_commit_callbacks(execute=True):
            evidence_drafts.turn_ended(str(conversation.id), str(command.id), "failed")

        assert {
            (c.status, c.reason.split(" Builder's reply")[0])
            for c in EvidenceImportCase.objects.filter(id__in=[c.id for c in cases])
        } == {("blocked", evidence_drafts.TURN_FAILED)}
        _cleanup_args(scheduled, cases[0], conversation)
        lease.refresh_from_db()
        assert lease.state == "expired"

    def test_a_failed_turn_says_what_the_builder_said(
        self, cases, user, scheduled, django_capture_on_commit_callbacks
    ):
        conversation = _start(cases, user)
        command = _command(conversation)
        # As the events ingest stores the sandbox's reply: no reply_to.
        HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=command.sequence + 1,
            role="assistant",
            content="I could not draft these cases.",
            state="completed",
        )

        with django_capture_on_commit_callbacks(execute=True):
            evidence_drafts.turn_ended(str(conversation.id), str(command.id), "failed")

        assert {
            c.reason
            for c in EvidenceImportCase.objects.filter(id__in=[c.id for c in cases])
        } == {
            f"{evidence_drafts.TURN_FAILED} Builder's reply: "
            '"I could not draft these cases."'
        }

    def test_a_long_reply_is_cut_at_a_word_and_never_through_a_value(
        self, cases, user, scheduled, django_capture_on_commit_callbacks
    ):
        conversation = _start(cases, user)
        command = _command(conversation)
        words = "I tried every record I could find " * 4
        HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=command.sequence + 1,
            role="assistant",
            content=f"{words}then wrote to jane.doe@example.com about it " * 3,
            state="completed",
        )

        with django_capture_on_commit_callbacks(execute=True):
            evidence_drafts.turn_ended(str(conversation.id), str(command.id), "failed")

        (reason,) = {
            c.reason
            for c in EvidenceImportCase.objects.filter(id__in=[c.id for c in cases])
        }
        opening = f"{evidence_drafts.TURN_FAILED} Builder's reply: \""
        assert len(reason) <= evidence_drafts.REASON_LENGTH
        assert reason.startswith(opening) and reason.endswith('…"')
        quoted = reason.removeprefix(opening).removesuffix('…"')
        # Whole words only, and the address is a whole token, never a fragment.
        allowed = {*f"{words} then wrote to about it".split(), "<EMAIL_ADDRESS>"}
        assert set(quoted.split()) <= allowed
        assert "jane" not in reason and "example" not in reason

    def test_a_turn_that_never_ends_is_settled_and_deleted_by_the_sweep(
        self, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        HostedHarnessJob._base_manager.filter(id=conversation.job_id).update(
            created_at=timezone.now()
            - evidence_drafts.DRAFTING_TIMEOUT
            - timedelta(minutes=1)
        )

        swept = evidence_drafts.sweep()

        assert swept == {"timed_out": 1, "forgotten": 1}
        assert {
            c.reason
            for c in EvidenceImportCase.objects.filter(id__in=[c.id for c in cases])
        } == {evidence_drafts.TIMED_OUT}
        assert not any(_gone(conversation).values())

    def test_sweep_does_not_overwrite_a_case_that_lands_after_waiting_read(
        self, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        HostedHarnessJob._base_manager.filter(id=conversation.job_id).update(
            created_at=timezone.now()
            - evidence_drafts.DRAFTING_TIMEOUT
            - timedelta(minutes=1)
        )
        landed, still_queued = cases[0], cases[1]
        original_exists = QuerySet.exists
        raced = False

        def land_after_exists(qs):
            nonlocal raced
            result = original_exists(qs)
            if not raced and result and qs.model is EvidenceImportCase:
                raced = True
                EvidenceImportCase.objects.filter(id=landed.id).update(
                    status=EvidenceImportCase.Status.DRAFTED,
                    scenario_key="landed_scenario",
                    scenario_name="Landed scenario",
                    reason="",
                    reason_code=EvidenceImportCase.ReasonCode.NONE,
                )
            return result

        with patch.object(QuerySet, "exists", land_after_exists):
            swept = evidence_drafts.sweep()

        assert raced is True
        assert swept == {"timed_out": 1, "forgotten": 1}
        landed.refresh_from_db()
        still_queued.refresh_from_db()
        assert landed.status == EvidenceImportCase.Status.DRAFTED
        assert landed.scenario_key == "landed_scenario"
        assert landed.reason == ""
        assert still_queued.status == EvidenceImportCase.Status.BLOCKED
        assert still_queued.reason == evidence_drafts.TIMED_OUT

    def test_sweep_skips_timeout_when_all_cases_land_before_lock(
        self, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        HostedHarnessJob._base_manager.filter(id=conversation.job_id).update(
            created_at=timezone.now()
            - evidence_drafts.DRAFTING_TIMEOUT
            - timedelta(minutes=1)
        )
        original_exists = QuerySet.exists
        raced = False

        def land_all_after_exists(qs):
            nonlocal raced
            result = original_exists(qs)
            if not raced and result and qs.model is EvidenceImportCase:
                raced = True
                EvidenceImportCase.objects.filter(id__in=[c.id for c in cases]).update(
                    status=EvidenceImportCase.Status.DRAFTED,
                    scenario_key="landed_scenario",
                    scenario_name="Landed scenario",
                    reason="",
                    reason_code=EvidenceImportCase.ReasonCode.NONE,
                )
            return result

        with patch.object(QuerySet, "exists", land_all_after_exists):
            swept = evidence_drafts.sweep()

        assert raced is True
        assert swept == {"timed_out": 0, "forgotten": 1}
        for case in cases:
            case.refresh_from_db()
            assert case.status == EvidenceImportCase.Status.DRAFTED
            assert case.reason == ""

    def test_a_young_turn_is_left_to_finish(self, cases, user, scheduled):
        conversation = _start(cases, user)

        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 0}
        assert _gone(conversation)["job"]

    @patch("simulate.tasks.evidence_drafts.close_old_connections", new=lambda: None)
    @patch("simulate.services.hosted_harness_gateway.get_sandbox_provider")
    def test_sweep_and_delayed_activity_retry_only_target_the_settled_job(
        self, get_provider, cases, user, scheduled, django_capture_on_commit_callbacks
    ):
        conversation = _start(cases[:1], user)
        lease = _lease(conversation)
        ref = lease.provider_ref
        evidence_import = cases[0].evidence_import
        with django_capture_on_commit_callbacks(execute=True):
            evidence_drafts.turn_ended(
                str(conversation.id), str(_command(conversation).id), "failed"
            )
        args = scheduled.forget.call_args.kwargs["args"]
        provider = get_provider.return_value
        provider.delete.side_effect = [TimeoutError("provider timed out"), False, True]

        with pytest.raises(HostedHarnessError, match="did not confirm"):
            forget_evidence_drafting._original_func(*args)
        lease.refresh_from_db()
        evidence_import.refresh_from_db()
        assert lease.provider_ref == ref
        assert evidence_import.drafting_job_id == conversation.job_id

        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 0}
        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert not any(_gone(conversation).values())

        next_chat = _start(cases[1:], user)
        next_lease = _lease(next_chat)
        forget_evidence_drafting._original_func(*args)
        # Import-only activities queued before the change defer to the sweep.
        forget_evidence_drafting._original_func(str(evidence_import.id))
        evidence_import.refresh_from_db()
        next_lease.refresh_from_db()
        assert evidence_import.drafting_job_id == next_chat.job_id
        assert next_lease.state == "active"
        assert [call.args[0] for call in provider.get.call_args_list] == [ref] * 3

    @patch("simulate.services.hosted_harness_gateway.get_sandbox_provider")
    def test_unavailable_provider_keeps_job_until_it_confirms_sandbox_is_absent(
        self, get_provider, cases, user, scheduled, caplog
    ):
        conversation = _start(cases, user)
        _lease(conversation)
        import_id = str(cases[0].evidence_import_id)
        get_provider.side_effect = SandboxProviderConfigurationError("not configured")
        with (
            caplog.at_level("WARNING", logger="simulate.hosted_harness_gateway"),
            pytest.raises(HostedHarnessError) as raised,
        ):
            evidence_drafts.forget(import_id)
        assert raised.value.code == "sandbox_provider_not_configured"
        assert raised.value.status_code == 503
        assert "not configured" in caplog.text
        assert _gone(conversation)["job"]

        get_provider.side_effect = None
        get_provider.return_value.get.side_effect = SandboxNotFoundError("already gone")
        evidence_drafts.forget(import_id)
        get_provider.return_value.get.assert_called_once()
        get_provider.return_value.delete.assert_not_called()
        assert not any(_gone(conversation).values())

    @patch("simulate.services.hosted_harness_gateway.get_sandbox_provider")
    def test_stop_discards_a_young_draft_before_sandbox_cleanup_is_confirmed(
        self, get_provider, cases, user, scheduled, django_capture_on_commit_callbacks
    ):
        conversation = _start(cases, user)
        lease = _lease(conversation)
        evidence_import = cases[0].evidence_import
        job = AgentFixIssueJob.no_workspace_objects.create(
            organization_id=evidence_import.organization_id,
            workspace_id=evidence_import.workspace_id,
            environment=evidence_import.environment,
            evidence_import=evidence_import,
            created_by=user,
        )
        provider = get_provider.return_value
        provider.delete.side_effect = [False, True]

        with django_capture_on_commit_callbacks(execute=True):
            stop_issue_job(job)

        job.refresh_from_db()
        evidence_import.refresh_from_db()
        assert job.ending["code"] == "stopped"
        assert evidence_import.deleted
        assert evidence_import.drafting_job_id == conversation.job_id
        provider.delete.assert_called_once()
        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert [call.args[0] for call in provider.get.call_args_list] == [
            lease.provider_ref,
            lease.provider_ref,
        ]
        assert not any(_gone(conversation).values())
        cases[0].refresh_from_db()
        assert cases[0].reason != evidence_drafts.TIMED_OUT

    @patch("simulate.services.hosted_harness_gateway.get_sandbox_provider")
    def test_sweep_retries_a_retired_chat_without_timing_out_its_pending_cases(
        self, get_provider, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        _lease(conversation)
        get_provider.return_value.delete.side_effect = [False, True]
        with pytest.raises(HostedHarnessError, match="did not confirm"):
            evidence_drafts.forget(str(cases[0].evidence_import_id))

        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert not any(_gone(conversation).values())
        for case in cases:
            case.refresh_from_db()
            # Not timed out: the case still waits in the queue for a batch.
            assert case.status == EvidenceImportCase.Status.QUEUED

    @patch("simulate.services.hosted_harness_gateway.get_sandbox_provider")
    def test_send_message_cannot_reopen_a_retained_chat(
        self, get_provider, cases, user, scheduled, settings
    ):
        settings.HARNESS_PUBLIC_BASE_URL = BASE_URL
        conversation = _start(cases, user)
        _lease(conversation)
        get_provider.return_value.delete.return_value = False
        with pytest.raises(HostedHarnessError, match="did not confirm"):
            evidence_drafts.forget(str(cases[0].evidence_import_id))

        job = conversation.job
        job.payload["metadata"]["authoring_object_key"] = "workspace.tar.gz"
        provider = HostedHarnessProvider()
        request = SimpleNamespace(
            user=user,
            validated_data={
                "content": "one more turn",
                "client_request_id": "after-stop",
                "kind": "user_message",
            },
        )
        with patch.object(provider, "_job", return_value=job):
            response = provider.send_message(request, job.id)

        assert (response.status_code, response.data["error"]) == (
            409,
            "conversation_closed",
        )
        assert HostedHarnessConversation._base_manager.get(job=job).deleted
        assert not conversation.messages.filter(client_request_id="after-stop").exists()
        scheduled.runtime.assert_not_called()

    def test_sweep_deletes_a_sandbox_created_after_its_claim_was_retired(
        self, starting_sandbox, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        provider = starting_sandbox
        provider.delete.side_effect = [False, True]
        ref = "sandbox-late"

        def retire_during_create(*args, **kwargs):
            with pytest.raises(HostedHarnessError) as waiting:
                evidence_drafts.forget(str(cases[0].evidence_import_id))
            assert waiting.value.code == "drafting_sandbox_start_pending"
            return SimpleNamespace(id=ref)

        provider.create.side_effect = retire_during_create
        started = HostedHarnessGateway().ensure_conversation_runtime(
            conversation.job, conversation=conversation, endpoint_base_url=BASE_URL
        )

        assert started is None
        lease = HostedHarnessConversationLease._base_manager.get(
            conversation=conversation
        )
        assert (lease.state, lease.provider_ref) == ("expired", ref)
        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert [call.args[0] for call in provider.get.call_args_list] == [ref, ref]
        assert not any(_gone(conversation).values())

    def test_database_outage_after_create_still_deletes_the_returned_sandbox(
        self, starting_sandbox, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        lease = _lease(conversation, state="starting")
        lease.provider_ref = "pending:first"
        lease.save(update_fields=["provider_ref"])
        provider = starting_sandbox
        ref = "sandbox-created-before-outage"
        provider.create.return_value = SimpleNamespace(id=ref)
        provider.delete.return_value = True

        with (
            patch.object(
                QuerySet,
                "update",
                side_effect=[
                    OperationalError("claim failed"),
                    OperationalError("offline"),
                ],
            ) as update,
            pytest.raises(OperationalError, match="claim failed"),
        ):
            HostedHarnessGateway()._start_chat_sandbox(
                conversation.job,
                conversation=conversation,
                endpoint_base_url=BASE_URL,
                claim_ref=lease.provider_ref,
            )

        assert update.call_count == 2
        assert provider.get.call_args.args[0] == ref
        provider.delete.assert_called_once_with(
            provider.get.return_value, timeout=120, wait=True
        )

    def test_sweep_releases_an_abandoned_start_after_its_deadline(
        self, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        lease = _lease(conversation, state="starting")
        lease.provider_ref = "pending:abandoned"
        lease.save(update_fields=["provider_ref"])
        with pytest.raises(HostedHarnessError, match="has not returned"):
            evidence_drafts.forget(str(cases[0].evidence_import_id))

        lease.expires_at = timezone.now() - timedelta(seconds=1)
        lease.save(update_fields=["expires_at"])
        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert not any(_gone(conversation).values())

    @patch("simulate.tasks.harness_nudges.schedule_sandbox_stop")
    def test_a_late_start_does_not_replace_the_next_claim(
        self, retry, starting_sandbox, cases, user, scheduled, settings
    ):
        from simulate.services.chat_sandbox_cleanup import retry_pending_sandbox_stops
        from simulate.tasks.harness_nudges import stop_harness_nudge_sandbox

        conversation = _start(cases, user)
        lease = _lease(conversation)
        provider = starting_sandbox
        provider.delete.side_effect = [False, False, True]
        ref = "sandbox-late"
        provider.create.return_value = SimpleNamespace(id=ref)
        HostedHarnessGateway()._start_chat_sandbox(
            conversation.job,
            conversation=conversation,
            endpoint_base_url=BASE_URL,
            claim_ref="pending:old-claim",
        )
        retry.assert_called_once_with(conversation.id, ref)
        args = [str(conversation.id), ref]
        with pytest.raises(RuntimeError, match="did not confirm"):
            stop_harness_nudge_sandbox._original_func(*args)
        # An accepted stop is still pending. It can also outlive a signing key.
        settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
        settings.SECRET_KEY = "new-test-signing-key"
        retry_pending_sandbox_stops()
        assert retry.call_count == 2
        retry.assert_called_with(*args)
        assert stop_harness_nudge_sandbox._original_func(*args) == "stopped"
        retry_pending_sandbox_stops()
        assert retry.call_count == 2
        lease.refresh_from_db()
        assert lease.state == "active"
        assert lease.provider_ref == f"sandbox-{conversation.id}"
        assert [call.args[0] for call in provider.get.call_args_list] == [ref] * 3

    @pytest.mark.parametrize("already_gone", [False, True])
    @patch("simulate.tasks.evidence_drafts.close_old_connections", new=lambda: None)
    def test_sweep_retries_a_rejected_stop_without_expiring_the_next_start(
        self, starting_sandbox, cases, user, scheduled, already_gone
    ):
        from simulate.tasks.evidence_drafts import sweep_stale_evidence_drafts
        from simulate.tasks.harness_nudges import stop_harness_nudge_sandbox

        conversation = _start(cases, user)
        leases = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation
        )
        old_ref = "sandbox-late"
        successor = "pending:successor"

        def replace_during_create(*args, **kwargs):
            replaced = leases.filter(state="starting").update(
                provider_ref=successor, fence_hash="f" * 64, token_hash="b" * 64
            )
            assert replaced == 1
            return SimpleNamespace(id=old_ref)

        provider = starting_sandbox
        provider.create.side_effect = replace_during_create
        provider.delete.return_value = False
        attempts = 1 + stop_harness_nudge_sandbox._metadata["max_retries"]
        sweep = sweep_stale_evidence_drafts._original_func
        idle = {"timed_out": 0, "forgotten": 0}
        unavailable = RuntimeError("dispatch unavailable")
        with patch.object(
            stop_harness_nudge_sandbox,
            "apply_async",
            side_effect=[unavailable, unavailable, object(), object()],
        ) as dispatch:
            lease = HostedHarnessGateway().ensure_conversation_runtime(
                conversation.job, conversation=conversation, endpoint_base_url=BASE_URL
            )
            conversation.refresh_from_db()
            assert (lease.state, lease.provider_ref, conversation.state) == (
                "starting",
                successor,
                "starting",
            )
            capability = issue_conversation_capability(
                conversation,
                claim_ref=successor,
                endpoint_base_url=BASE_URL,
                provider_ref="sandbox-successor",
                attempt=None,
                ttl_seconds=600,
            )
            assert capability is not None
            assert sweep() == idle  # Dispatch still unavailable.
            assert sweep() == idle  # Workflow accepted.
            args = [str(conversation.id), old_ref]
            assert [c.kwargs["args"] for c in dispatch.call_args_list] == [args] * 3
            for _ in range(attempts):
                with pytest.raises(RuntimeError, match="did not confirm"):
                    stop_harness_nudge_sandbox._original_func(*args)

            # After the accepted workflow exhausts its attempts, the next sweep
            # must start another stop for the same sandbox, not the replacement.
            assert sweep() == idle
            assert [c.kwargs["args"] for c in dispatch.call_args_list] == [args] * 4
            if already_gone:
                provider.get.side_effect = SandboxNotFoundError("already gone")
            else:
                provider.delete.return_value = True
            assert stop_harness_nudge_sandbox._original_func(*args) == "stopped"
            assert sweep() == idle
            assert dispatch.call_count == 4

        refs = [call.args[0] for call in provider.get.call_args_list]
        assert refs == [old_ref] * (attempts + 2)
        lease.refresh_from_db()
        assert (lease.state, lease.provider_ref) == ("starting", "sandbox-successor")
        assert _command(conversation).state == "queued"

    @pytest.mark.parametrize("replaced", [False, True])
    @pytest.mark.parametrize(
        "code",
        ["conversation_workspace_prepare_failed", "authoring_artifacts_not_found"],
    )
    @patch("simulate.tasks.harness_nudges.schedule_sandbox_stop")
    def test_failure_after_capability_issue_only_settles_its_own_start(
        self, retry, starting_sandbox, cases, user, scheduled, replaced, code
    ):
        conversation = _start(cases, user)
        leases = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation
        )
        sandbox = Mock(id="sandbox-first")

        def fail_setup(*args):
            if replaced:
                updated = leases.filter(provider_ref=sandbox.id).update(
                    provider_ref="pending:successor", fence_hash="f" * 64
                )
                assert updated == 1
            raise HostedHarnessError(code, "could not prepare chat")

        sandbox.fs.upload_file.side_effect = fail_setup
        starting_sandbox.create.return_value = sandbox
        starting_sandbox.delete.return_value = False
        with pytest.raises(HostedHarnessError, match="could not prepare chat"):
            HostedHarnessGateway().ensure_conversation_runtime(
                conversation.job, conversation=conversation, endpoint_base_url=BASE_URL
            )

        retry.assert_called_once_with(conversation.id, sandbox.id)
        conversation.refresh_from_db()
        lease = leases.get()
        if replaced:
            assert lease.provider_ref == "pending:successor"
            assert lease.state == "starting"
            assert conversation.state == "starting"
            assert _command(conversation).state == "queued"
        else:
            assert lease.state == "expired"
            if code == "authoring_artifacts_not_found":
                assert conversation.state == "retired"
                assert _command(conversation).state == "failed"
            else:
                assert conversation.state == "degraded"
                assert _command(conversation).state == "queued"

    def test_a_deletion_that_stopped_part_way_is_finished_by_the_sweep(
        self, cases, user, scheduled, storage
    ):
        conversation = _start(cases, user)
        command = _command(conversation)
        _save(conversation, command, storage, [])
        EvidenceImportCase.objects.filter(id__in=[c.id for c in cases]).update(
            status="blocked", reason="x"
        )
        storage.remove_object = lambda _bucket, _key: (_ for _ in ()).throw(
            OSError("store down")
        )

        with pytest.raises(OSError):
            evidence_drafts.forget(str(cases[0].evidence_import_id))
        assert _gone(conversation)["job"]

        storage.remove_object = lambda _bucket, key: storage.objects.pop(key, None)
        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert not any(_gone(conversation).values())


def test_the_turn_says_what_each_case_records(cases, user, scheduled):
    conversation = evidence_drafts.start_drafting(
        cases[0].evidence_import,
        [str(case.id) for case in cases],
        endpoint_base_url=BASE_URL,
        user=user,
        shows={str(cases[0].id): "failure", str(cases[1].id): "success"},
    )

    content = _command(conversation).content
    assert evidence_drafts.SHOWN["failure"] in content
    assert evidence_drafts.SHOWN["success"] in content
    assert "contradicts what the person says it records" in content
    # Production sources are regression evidence, and never called simulated.
    assert "Draft one regression scenario" in content
    assert "from the production evidence" in content
    assert "Simulator project" not in content


def test_a_simulator_projects_calls_are_never_called_production(
    cases, user, scheduled, organization, workspace
):
    from simulate.selectors.evidence_import import evidence_document, import_bundle

    evidence_import = cases[0].evidence_import
    case_ids = [str(case.id) for case in cases]
    found = {case.source_id: _evidence(case.source_id) for case in cases}
    project = evidence_import.project
    with patch(
        "simulate.selectors.evidence_import.observe_evidence", return_value=found
    ):
        # A production project's session.
        production = import_bundle(evidence_import)
        production_text = evidence_document(evidence_import, case_ids)
        # A provider-backed project (Vapi, Retell) carries the Simulator source
        # but holds the agent's real calls: production evidence still.
        project.source = "simulator"
        project.save(update_fields=["source"])
        evidence_import.source_kind = "call"
        evidence_import.save(update_fields=["source_kind"])
        provider = import_bundle(evidence_import)
        provider_text = evidence_document(evidence_import, case_ids)
        # A simulation agent's own project: our simulated calls.
        project.simulation_agent = AgentDefinition.objects.create(
            agent_name="Simulated caller target",
            agent_type="voice",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        project.save(update_fields=["simulation_agent"])
        evidence_import.refresh_from_db()
        simulated = import_bundle(evidence_import)
        simulated_text = evidence_document(evidence_import, case_ids)

    assert provider.simulated is False
    assert "These are production calls: each case is regression evidence." in (
        provider_text
    )
    assert production.simulated is False
    assert "These are production sessions: each case is regression evidence." in (
        production_text
    )
    assert "Simulator project" not in production_text
    assert simulated.simulated is True
    assert (
        "These calls come from a Simulator project: simulated, not production."
        in simulated_text
    )
    assert "production calls" not in simulated_text

    # The builder is told the same, and asked for tests, never regression tests.
    cases[0].evidence_import.refresh_from_db()
    conversation = evidence_drafts.start_drafting(
        cases[0].evidence_import,
        case_ids,
        endpoint_base_url=BASE_URL,
        user=user,
        shows={str(cases[0].id): "failure", str(cases[1].id): "success"},
    )
    content = _command(conversation).content
    assert "from the simulated calls" in content
    assert "not production" in content
    assert "production evidence" not in content
    assert evidence_drafts.SHOWN_NOT_PRODUCTION["failure"] in content
    assert evidence_drafts.SHOWN_NOT_PRODUCTION["success"] in content
    assert "regression" not in content


def test_the_bundle_says_while_drafting_runs(cases, user, scheduled):
    from simulate.selectors.evidence_import import import_bundle

    evidence_import = cases[0].evidence_import
    found = {case.source_id: _evidence(case.source_id) for case in cases}
    with patch(
        "simulate.selectors.evidence_import.observe_evidence", return_value=found
    ):
        assert import_bundle(evidence_import).drafting is False
        _start(cases, user)
        evidence_import.refresh_from_db()
        assert import_bundle(evidence_import).drafting is True


def test_the_draft_answer_says_drafting_has_started(
    environment, cases, user, scheduled, versioning_on, settings
):
    # The review keeps this answer and asks again only while it says drafting, so
    # an answer read before the drafting job was linked would leave it waiting.
    settings.HARNESS_PUBLIC_BASE_URL = BASE_URL

    response = _draft(environment, cases, user)

    assert response.status_code == 202, response.content
    assert response.json()["drafting"] is True


def _draft(environment, cases, user):
    """Press Draft on every case, as the review does."""
    api = APIClient()
    api.force_authenticate(user=user)
    api.credentials(HTTP_X_WORKSPACE_ID=str(environment.workspace_id))
    found = {case.source_id: _evidence(case.source_id) for case in cases}
    with patch(
        "simulate.selectors.evidence_import.observe_evidence", return_value=found
    ):
        return api.post(
            f"/simulate/api/harness-environments/{environment.id}"
            f"/evidence-imports/{cases[0].evidence_import_id}/draft/",
            {"case_ids": [str(case.id) for case in cases]},
            format="json",
        )


@pytest.mark.parametrize(
    "production, opening",
    [
        (
            True,
            "Draft one regression scenario for each case below from the transcripts",
        ),
        (False, "did not say they come from production"),
    ],
)
def test_a_transcript_import_is_drafted_as_the_person_said(
    environment, user, scheduled, production, opening
):
    from simulate.services.evidence_import import (
        TranscriptInput,
        create_transcript_import,
    )

    made = create_transcript_import(
        environment=environment,
        transcripts=[
            TranscriptInput(
                "Acme escalation", "text", "User: Refund me\nAgent: Done twice."
            )
        ],
        production=production,
        user=user,
    )
    [case] = made.cases.all()
    conversation = evidence_drafts.start_drafting(
        made,
        [str(case.id)],
        endpoint_base_url=BASE_URL,
        user=user,
        shows={str(case.id): "failure"},
    )

    content = _command(conversation).content
    assert opening in content
    assert "(the transcript transcript-1 in the evidence)" in content
    asks = evidence_drafts.SHOWN if production else evidence_drafts.SHOWN_NOT_PRODUCTION
    assert asks["failure"] in content
    assert ("regression" in content) is production
    # The person's name for it stays out of the turn; the sandbox reads the
    # stored, redacted text, never Observe.
    assert "Acme escalation" not in content
    with patch(
        "simulate.selectors.evidence_import.observe_evidence",
        side_effect=AssertionError("Observe was read"),
    ):
        document = evidence_drafts.sandbox_evidence(conversation).decode()
    assert "[turn 2] agent: Done twice." in document
    assert "transcripts a person added" in document


@pytest.mark.parametrize(
    "production, opening",
    [
        (
            True,
            "Draft one regression scenario for each case below from the dataset rows",
        ),
        (False, "did not say they come from production"),
    ],
)
def test_a_dataset_import_is_drafted_from_its_expected_outcome(
    environment, user, scheduled, dataset, columns, rows, production, opening
):
    """The one place the expected outcome's weight against policy is pinned: the
    builder writes the expected behaviour from the row, and policy wins a
    conflict."""
    from simulate.pydantic_schemas.evidence_import import DatasetColumns
    from simulate.services.evidence_import import create_dataset_import

    made, _ = create_dataset_import(
        environment=environment,
        dataset=dataset,
        columns=DatasetColumns(
            conversation=columns["chat"].id,
            labels=[columns["intent"].id],
            expected=columns["expected"].id,
        ),
        row_ids=[str(rows[0].id)],
        production=production,
        user=user,
    )
    [case] = made.cases.all()
    conversation = evidence_drafts.start_drafting(
        made,
        [str(case.id)],
        endpoint_base_url=BASE_URL,
        user=user,
        shows={str(case.id): "failure"},
    )

    content = _command(conversation).content
    assert opening in content
    assert f"(the dataset row {rows[0].id} in the evidence)" in content
    assert evidence_drafts.EXPECTED_OUTCOME_RULE in content
    assert "the policy wins" in content
    assert ("regression" in content) is production
    with patch(
        "simulate.selectors.evidence_import.observe_evidence",
        side_effect=AssertionError("Observe was read"),
    ):
        document = evidence_drafts.sandbox_evidence(conversation).decode()
    assert f"[expected outcome]: {EXPECTED}" in document
    assert "rows a person picked from dataset" in document


def test_a_dataset_row_imported_again_is_read_before_the_environment_row_lock(
    environment, user, dataset, columns, rows
):
    """The row a new import repeats is read again to tell a repeat from a row that
    changed, and that read is made before the environment's row is locked."""
    from simulate.pydantic_schemas.evidence_import import DatasetColumns
    from simulate.services import evidence_import as service

    def import_row():
        made, _ = service.create_dataset_import(
            environment=environment,
            dataset=dataset,
            columns=DatasetColumns(
                conversation=columns["chat"].id,
                labels=[columns["intent"].id],
                expected=columns["expected"].id,
            ),
            row_ids=[str(rows[0].id)],
            production=True,
            user=user,
        )
        return made

    first = import_row()
    read = service.current_evidence
    locked_at_read = []

    with CaptureQueriesContext(connection) as seen:

        def traced(*args, **kwargs):
            locked_at_read.append(
                any(
                    "FOR UPDATE" in query["sql"]
                    and HostedHarnessJob._meta.db_table in query["sql"]
                    for query in seen.captured_queries
                )
            )
            return read(*args, **kwargs)

        with patch.object(service, "current_evidence", traced):
            second = import_row()

    # One read, of the first import's row: made before the lock (False). Without
    # the read made ahead it is made under the lock and noted True.
    assert locked_at_read == [False]
    [original] = first.cases.all()
    [repeat] = second.cases.all()
    assert (original.status, repeat.status) == ("pending", "duplicate")
    assert repeat.duplicate_of_id == original.id


def test_only_a_dataset_turn_carries_the_expected_outcome_rule(cases, user, scheduled):
    conversation = _start(cases, user)

    assert evidence_drafts.EXPECTED_OUTCOME_RULE not in _command(conversation).content


class TestDeletedWhileDrafting:
    """The environment's imports go with it. One still drafting keeps its drafting
    chat, sandbox and job until they are deleted too, though the import is gone."""

    @patch("simulate.services.hosted_harness_gateway.get_sandbox_provider")
    def test_failed_delete_retires_the_chat_but_keeps_its_ref_for_the_sweep(
        self,
        get_provider,
        environment,
        cases,
        user,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        conversation = _start(cases, user)
        ref = f"sandbox-{conversation.id}"
        capability = issue_conversation_capability(
            conversation,
            endpoint_base_url=BASE_URL,
            provider_ref=ref,
            attempt=None,
            ttl_seconds=600,
        )
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {capability.token}",
            HTTP_X_HARNESS_CONVERSATION_FENCE=capability.fence,
        )
        commands = f"/simulate/api/harness/conversations/{conversation.id}/commands/"
        assert client.get(commands).status_code == 200
        with (
            patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete_environment(environment)
        args = _cleanup_args(scheduled, cases[0], conversation)

        provider = get_provider.return_value
        provider.delete.side_effect = [False, True]
        with pytest.raises(HostedHarnessError, match="did not confirm"):
            evidence_drafts.forget(*args)

        response = client.get(commands)
        assert (response.status_code, response.data["error"]) == (
            409,
            "conversation_lease_inactive",
        )
        conversation.refresh_from_db()
        assert conversation.state == "retired"
        # Even past the recovery backoff the outstanding command is not restarted.
        HostedHarnessConversation._base_manager.filter(id=conversation.id).update(
            updated_at=timezone.now() - timedelta(minutes=5)
        )
        assert recover_stalled_conversations(scheduled.runtime)["candidates"] == 0
        assert evidence_drafts.sweep() == {"timed_out": 0, "forgotten": 1}
        assert [call.args[0] for call in provider.get.call_args_list] == [ref, ref]
        assert not any(_gone(conversation).values())

    def test_the_sweep_deletes_a_deleted_imports_drafting_chat(
        self, environment, cases, user, scheduled
    ):
        conversation = _start(cases, user)
        with patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow"):
            delete_environment(environment)

        with patch("simulate.services.hosted_harness_gateway.HostedHarnessGateway"):
            swept = evidence_drafts.sweep()

        assert swept["forgotten"] == 1
        assert not any(_gone(conversation).values())


@pytest.fixture
def plan(monkeypatch):
    """The organization's plan, as the metering service answers each check."""
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering
    from simulate.services import harness_usage

    plan = SimpleNamespace(asked=[], answer=CheckResult(allowed=True))

    def check_usage(org_id, event_type, amount=0):
        plan.asked.append((org_id, event_type))
        return plan.answer

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(metering, "check_usage", check_usage)
    return plan


@pytest.mark.requires_ee
class TestAuthoringLimit:
    """A drafting turn is a builder turn the organization pays for, so Draft asks
    the plan first, as every other builder turn does."""

    def test_an_organization_at_its_limit_is_refused_and_nothing_is_made(
        self, environment, cases, user, scheduled, plan, settings
    ):
        from ee.usage.schemas.events import CheckResult

        settings.HARNESS_PUBLIC_BASE_URL = BASE_URL
        plan.answer = CheckResult(
            allowed=False,
            error_code="BUDGET_PAUSED",
            dimension="ai_credits",
            reason="Authoring is paused by your budget",
            current_usage=12,
            limit=12,
        )
        jobs = HostedHarnessJob._base_manager.count()

        response = _draft(environment, cases, user)

        assert response.status_code == 402, response.content
        # The review shows the message as it came, so the person reads why.
        assert response.json()["error_code"] == "BUDGET_PAUSED"
        assert response.json()["message"] == "Authoring is paused by your budget"
        evidence_import = EvidenceImport.objects.get(id=cases[0].evidence_import_id)
        assert evidence_import.drafting_job_id is None
        assert HostedHarnessJob._base_manager.count() == jobs
        assert not HostedHarnessConversationMessage._base_manager.filter(
            payload___origin=evidence_drafts.ORIGIN
        ).exists()

    def test_under_its_limit_it_drafts(
        self, environment, cases, user, scheduled, plan, settings
    ):
        settings.HARNESS_PUBLIC_BASE_URL = BASE_URL

        response = _draft(environment, cases, user)

        assert response.status_code == 202, response.content
        assert response.json()["drafting"] is True
        assert (str(environment.organization_id), "harness_authoring") in plan.asked
