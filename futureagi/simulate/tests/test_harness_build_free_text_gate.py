"""Server-side free-text gate tests (D6, PLAT-3 §6.8)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessJob,
)
from simulate.services.harness_build_questions import (
    FREE_TEXT_BLOCK_MESSAGE,
    open_warm_question,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_conversation import enqueue_message
from simulate.services.hosted_harness_gateway import HostedHarnessGateway

pytestmark = pytest.mark.django_db


def _make_job(
    organization, workspace, *, state=HostedHarnessJob.State.RUNNING, metadata=None
):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=state,
        current_stage="validating_environment"
        if state == HostedHarnessJob.State.RUNNING
        else str(state),
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={
            "source": {"kind": "github", "repository": "acme/bot"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "metadata": metadata or {},
        },
    )


def test_blocks_user_message_and_adjust_during_build_when_flag_on(
    organization, workspace, user, settings
):
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = True
    job = _make_job(organization, workspace)

    # 1. Internal enqueue_message (used by _ask_harness_to_build / rebuilds) is NOT blocked.
    conv, internal_msg, created = enqueue_message(
        job,
        content="Internal build kickoff",
        client_request_id="internal-kickoff-1",
        kind="user_message",
    )
    assert created is True
    assert internal_msg.content == "Internal build kickoff"

    # 2. HTTP conversation/messages user_message -> 409 build_in_progress
    client = APIClient()
    client.force_authenticate(user=user)
    resp = client.post(
        f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
        {
            "content": "Hey builder",
            "client_request_id": "ft-block-http-1",
            "kind": "user_message",
        },
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "build_in_progress"
    assert resp.json()["message"] == FREE_TEXT_BLOCK_MESSAGE

    # 3. HTTP harness-jobs/{id}/adjust/ -> 409 build_in_progress
    adj_resp = client.post(
        f"/simulate/api/harness-jobs/{job.id}/adjust/",
        {"instruction": "Change the scenario count"},
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert adj_resp.status_code == 409
    assert adj_resp.json()["error"] == "build_in_progress"
    assert adj_resp.json()["message"] == FREE_TEXT_BLOCK_MESSAGE

    # 4. HTTP hosted-harness/conversations/{id}/adjust/ (conversation viewset) -> 409
    from simulate.services.hosted_harness_conversation import (
        issue_conversation_capability,
    )

    cap = issue_conversation_capability(
        conv,
        endpoint_base_url="https://api.futureagi.test",
        provider_ref="sbx-1",
        ttl_seconds=600,
        attempt=None,
    )
    conv_adj_resp = APIClient().post(
        f"/simulate/api/harness/conversations/{conv.id}/adjust/",
        {"instruction": "Change scenarios"},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {cap.token}",
        HTTP_X_HARNESS_CONVERSATION_FENCE=cap.fence,
    )
    assert conv_adj_resp.status_code == 409, conv_adj_resp.content
    assert conv_adj_resp.json()["error"] == "build_in_progress"
    assert conv_adj_resp.json()["message"] == FREE_TEXT_BLOCK_MESSAGE

    # 5. Gateway adjust() directly -> 409 build_in_progress
    with pytest.raises(HostedHarnessError) as adj_exc:
        HostedHarnessGateway(require_provider=False).adjust(
            job, {"instruction": "Change scenarios"}
        )
    assert adj_exc.value.code == "build_in_progress"
    assert adj_exc.value.status_code == 409


def test_design_and_customization_conversations_are_exempt(
    organization, workspace, user, settings
):
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = True
    design_job = _make_job(
        organization,
        workspace,
        metadata={"design": {"kind": "draft", "agent_type": "chat"}},
    )
    client = APIClient()
    client.force_authenticate(user=user)
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ):
        resp = client.post(
            f"/simulate/api/harness-jobs/{design_job.id}/conversation/messages/",
            {
                "content": "Add a refund scenario",
                "client_request_id": "design-http-ok-1",
                "kind": "user_message",
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp.status_code == 202, resp.content

    custom_job = _make_job(
        organization,
        workspace,
        metadata={"customization": {"release_id": str(uuid4())}},
    )
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ):
        resp2 = client.post(
            f"/simulate/api/harness-jobs/{custom_job.id}/conversation/messages/",
            {
                "content": "Adjust tone",
                "client_request_id": "custom-http-ok-1",
                "kind": "user_message",
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp2.status_code == 202, resp2.content


def test_cancel_interrupt_and_build_question_response_allowed_when_blocked(
    organization, workspace, user, settings
):
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = True
    job = _make_job(organization, workspace)
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.RUNNING,
    )
    client = APIClient()
    client.force_authenticate(user=user)

    # cancel_operation is allowed via HTTP
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ):
        cancel_resp = client.post(
            f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
            {
                "content": "Stop",
                "client_request_id": "allow-cancel-http-1",
                "kind": "cancel_operation",
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert cancel_resp.status_code == 202, cancel_resp.content

    # interrupt is allowed via HTTP
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ):
        int_resp = client.post(
            f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
            {
                "content": "Interrupt",
                "client_request_id": "allow-interrupt-http-1",
                "kind": "interrupt",
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert int_resp.status_code == 202, int_resp.content

    # user_response to an open build question is allowed via HTTP
    open_warm_question(
        job,
        attempt,
        {
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "question_id": "q_abcdef1234567890",
            "type": "choose_entrypoint",
            "subject": "entrypoint",
            "secret": False,
            "multi": False,
            "options": ["a.py", "b.py"],
            "options_only": True,
            "evidence": [],
            "title": "Which file starts your agent?",
            "body": "We found more than one way to start it.",
            "primary_label": "Continue",
            "warm_until": None,
            "parked": False,
            "expires_at": None,
        },
        sandbox=None,
    )
    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    with patch(
        "simulate.services.harness_build_questions._live_sandbox_for_job",
        return_value=None,
    ):
        resp_build = client.post(
            f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
            {
                "content": "a.py",
                "client_request_id": "allow-build-resp-http-1",
                "kind": "user_response",
                "reply_to": conv.blocking_input["message_id"],
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp_build.status_code == 202, resp_build.content


def test_flag_off_preserves_existing_behavior(organization, workspace, user, settings):
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = False
    job = _make_job(organization, workspace)
    client = APIClient()
    client.force_authenticate(user=user)
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ):
        resp = client.post(
            f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
            {
                "content": "Free text allowed when flag off",
                "client_request_id": "flag-off-http-1",
                "kind": "user_message",
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert resp.status_code == 202, resp.content
