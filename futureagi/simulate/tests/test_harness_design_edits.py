import uuid

import pytest
from rest_framework.test import APIClient

from simulate.models import (
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services import harness_designs
from simulate.services.harness_design_edits import EDITS_KEY
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_conversation import (
    enqueue_message,
    pending_commands,
)
from simulate.tests.test_harness_provider import _v1_payload

PROPOSAL = {
    "one_liner": "A hotel front desk",
    "summary": "Guests book and cancel rooms.",
    "records": [
        "hotels (hotel_id TEXT PK, city TEXT)",
        "bookings (booking_id TEXT PK, hotel_id TEXT)",
    ],
    "tools": [
        "search_hotels(city: string): lists the hotels in a city",
        "book_room(hotel_id: string): writes a row to bookings",
    ],
    "rules": [
        "Only book a hotel that search_hotels returned (agent_policy)",
        "Refunds over 200 need a manager (agent_policy)",
    ],
    "people": ["Guest", "Front desk manager"],
    "use_cases": ["Book a room", "Cancel a booking"],
    "dependencies": [],
}
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
OPTIONS = [
    {
        "id": "approve",
        "label": "Build this",
        "description": "Approve the design and start building",
    },
    {
        "id": "change",
        "label": "Change something",
        "description": "Say what to change first",
    },
]
URL = "/simulate/api/harness-environments/{}/design-edits/"
MESSAGES = "/simulate/api/harness-jobs/{}/conversation/messages/"


def _offer(digest=DIGEST):
    return {
        "accepted": True,
        "proposal_digest": digest,
        "sections": ["records", "tools", "rules", "people", "use_cases"],
        "max_rule_chars": 2000,
    }


@pytest.fixture
def client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


@pytest.fixture
def scheduled(settings, monkeypatch):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    calls = []
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda conversation_id, base_url: calls.append((conversation_id, base_url)),
    )
    return calls


def _design_job(user, workspace, payload=None):
    job, _ = create_hosted_job(
        user.organization,
        payload or _v1_payload(),
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
    )
    if payload is None:
        job.payload = {
            **job.payload,
            "metadata": {
                **(job.payload.get("metadata") or {}),
                "design": {"name": "desk"},
            },
        }
        job.save(update_fields=["payload"])
    enqueue_message(job, content="Design it", client_request_id="design-1")
    return job


@pytest.fixture
def design(user, workspace):
    return _design_job(user, workspace)


def _ask(job, *, offer=None, proposal=PROPOSAL, with_offer=True, options=OPTIONS):
    conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
    question = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=conversation.next_message_sequence,
        role=HostedHarnessConversationMessage.Role.ASSISTANT,
        kind=HostedHarnessConversationMessage.Kind.QUESTION,
        state=HostedHarnessConversationMessage.State.COMPLETED,
        content="Build this design?",
        payload={"prompt": "Build this design?", "options": options},
    )
    conversation.next_message_sequence += 1
    conversation.state = HostedHarnessConversation.State.WAITING_FOR_USER
    conversation.blocking_input = {
        "message_id": str(question.id),
        "kind": "question_requested",
        "prompt": "Build this design?",
        "options": options,
        "design_proposal": proposal,
        **({"design_edits": offer or _offer()} if with_offer else {}),
    }
    conversation.save(
        update_fields=["next_message_sequence", "state", "blocking_input"]
    )
    return question


def _get(client, workspace, job, path=""):
    return client.get(URL.format(job.id) + path, HTTP_X_WORKSPACE_ID=str(workspace.id))


def _post(client, workspace, path, body):
    return client.post(path, body, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id))


def _edit(client, workspace, job, op, section, index, text=None):
    body = {"op": op, "section": section, "index": index}
    if text is not None:
        body["text"] = text
    return _post(client, workspace, URL.format(job.id) + "edits/", body)


def _undo(client, workspace, job, edit_id):
    return client.delete(
        URL.format(job.id) + f"edits/{edit_id}/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _approve(client, workspace, job, revision=None):
    if revision is None:
        revision = _get(client, workspace, job).json()["revision"]
    return _post(
        client, workspace, URL.format(job.id) + "approve/", {"revision": revision}
    )


def _reply(client, workspace, job, question, content, request_id="reply-1"):
    return _post(
        client,
        workspace,
        MESSAGES.format(job.id),
        {
            "content": content,
            "client_request_id": request_id,
            "kind": "user_response",
            "reply_to": str(question.id),
        },
    )


def _stored(job):
    job.refresh_from_db()
    return job.payload["metadata"].get(EDITS_KEY)


def _answer(job, question):
    return HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job=job, reply_to=question.id
    )


@pytest.mark.django_db
class TestEdits:
    def test_the_page_reads_the_open_question_and_its_offer(
        self, client, workspace, design
    ):
        question = _ask(design)

        body = _get(client, workspace, design).json()

        assert body["status"] == "awaiting_approval"
        assert body["accepted"] is True
        assert body["question_id"] == str(question.id)
        assert body["proposal_digest"] == DIGEST
        assert body["max_rule_chars"] == 2000
        assert body["edits"] == []

    def test_no_open_question_reads_as_closed(self, client, workspace, design):
        body = _get(client, workspace, design).json()

        assert (body["status"], body["accepted"], body["edits"]) == (
            "closed",
            False,
            [],
        )

    def test_items_are_removed_and_a_rule_reworded_by_position(
        self, client, workspace, design
    ):
        _ask(design)

        for op, section, index, text in (
            ("remove", "tools", 1, None),
            ("remove", "records", 0, None),
            ("remove", "people", 1, None),
            ("remove", "use_cases", 0, None),
            ("edit", "rules", 1, "Refunds over 500 need a manager"),
        ):
            response = _edit(client, workspace, design, op, section, index, text)
            assert response.status_code == 200, response.json()

        edits = response.json()["edits"]
        assert [(e["op"], e["section"], e["index"]) for e in edits] == [
            ("remove", "tools", 1),
            ("remove", "records", 0),
            ("remove", "people", 1),
            ("remove", "use_cases", 0),
            ("edit", "rules", 1),
        ]
        assert edits[-1]["text"] == "Refunds over 500 need a manager"
        assert all(len(e["edit_id"]) == 32 for e in edits)

    def test_a_rule_reworded_again_keeps_only_the_last_wording(
        self, client, workspace, design
    ):
        _ask(design)
        _edit(client, workspace, design, "edit", "rules", 0, "First")

        edits = _edit(client, workspace, design, "edit", "rules", 0, "Second").json()[
            "edits"
        ]

        assert [(e["index"], e["text"]) for e in edits] == [(0, "Second")]

    @pytest.mark.parametrize(
        "body, status, code",
        [
            (("edit", "tools", 0, "x"), 422, "design_edit_invalid"),
            (("remove", "records", 5, None), 404, "design_item_not_found"),
            (("edit", "rules", 0, "x" * 2001), 400, None),
            (("edit", "rules", 0, "   "), 400, None),
        ],
        ids=["reword a tool", "unknown index", "too long", "blank rule"],
    )
    def test_a_change_the_builder_cannot_take_is_refused(
        self, client, workspace, design, body, status, code
    ):
        _ask(design)

        response = _edit(client, workspace, design, *body)

        assert response.status_code == status
        if code:
            assert response.json()["error"] == code
        assert _stored(design) is None

    def test_the_last_use_case_and_a_removed_item_stay(self, client, workspace, design):
        _ask(design)
        _edit(client, workspace, design, "remove", "use_cases", 0)

        last = _edit(client, workspace, design, "remove", "use_cases", 1)
        again = _edit(client, workspace, design, "remove", "use_cases", 0)

        assert (last.status_code, last.json()["error"]) == (
            422,
            "design_keep_one_use_case",
        )
        assert (again.status_code, again.json()["error"]) == (
            422,
            "design_edit_invalid",
        )

    def test_a_change_is_undone_by_its_id_once(self, client, workspace, design):
        _ask(design)
        edit_id = _edit(client, workspace, design, "remove", "tools", 0).json()[
            "edits"
        ][0]["edit_id"]

        undone = _undo(client, workspace, design, edit_id)
        again = _undo(client, workspace, design, edit_id)

        assert (undone.status_code, undone.json()["edits"]) == (200, [])
        assert (again.status_code, again.json()["error"]) == (409, "design_edit_gone")

    def test_records_and_tools_name_what_else_mentions_them(
        self, client, workspace, design
    ):
        _ask(design)

        record = _get(
            client, workspace, design, "impact/?section=records&index=1"
        ).json()
        tool = _get(client, workspace, design, "impact/?section=tools&index=0").json()

        assert record["tools"] == [
            {"name": "book_room", "reason": "reads or changes bookings"}
        ]
        assert tool["tools"] == []
        assert tool["rules"] == [{"index": 0, "text": PROPOSAL["rules"][0]}]

    def test_an_older_builder_offers_no_edits(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design, with_offer=False)

        view = _get(client, workspace, design).json()
        edit = _edit(client, workspace, design, "remove", "tools", 0)
        approve = _approve(client, workspace, design, view["revision"])

        assert view["accepted"] is False
        assert (edit.status_code, edit.json()["error"]) == (
            409,
            "design_edits_unavailable",
        )
        assert approve.json()["error"] == "design_edits_unavailable"
        chat = _reply(client, workspace, design, question, "Build this")
        assert chat.status_code == 202
        assert "design_edits" not in _answer(design, question).payload


@pytest.mark.django_db
class TestApprove:
    def test_the_approval_carries_the_changes_to_the_builder(
        self,
        client,
        workspace,
        design,
        scheduled,
        django_capture_on_commit_callbacks,
    ):
        question = _ask(design)
        _edit(client, workspace, design, "edit", "rules", 0, "Book only listed hotels")
        _edit(client, workspace, design, "remove", "rules", 0)
        _edit(client, workspace, design, "remove", "people", 1)
        _edit(client, workspace, design, "edit", "rules", 1, "Over 500 needs a manager")
        _edit(client, workspace, design, "remove", "tools", 1)

        with django_capture_on_commit_callbacks(execute=True):
            response = _approve(client, workspace, design)

        assert response.status_code == 200, response.json()
        assert response.json()["status"] == "approved"
        answer = _answer(design, question)
        assert answer.content == "Build this"
        sent = {
            "proposal_digest": DIGEST,
            "edits": [
                {"op": "remove", "section": "tools", "index": 1},
                {"op": "remove", "section": "rules", "index": 0},
                {
                    "op": "edit",
                    "section": "rules",
                    "index": 1,
                    "text": "Over 500 needs a manager",
                },
                {"op": "remove", "section": "people", "index": 1},
            ],
        }
        assert answer.payload["design_edits"] == sent
        conversation = HostedHarnessConversation.no_workspace_objects.get(job=design)
        command = next(
            one
            for one in pending_commands(conversation, after=0)["commands"]
            if one["message_id"] == str(answer.id)
        )
        assert command["payload"]["content"] == "Build this"
        assert command["payload"]["reply_to"] == str(question.id)
        assert command["payload"]["design_edits"] == sent
        assert conversation.blocking_input is None
        assert scheduled == [(str(conversation.id), "https://platform.example.com")]
        assert harness_designs.design_phase(design) is None

    def test_an_approval_without_changes_sends_none(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design)

        assert _approve(client, workspace, design).status_code == 200

        assert "design_edits" not in _answer(design, question).payload

    def test_a_card_without_approve_refuses_the_approval(
        self, client, workspace, design, scheduled
    ):
        question = _ask(
            design,
            options=[
                {"id": "chat", "label": "Chat"},
                {"id": "voice", "label": "Voice call"},
            ],
        )
        _edit(client, workspace, design, "remove", "tools", 0)

        response = _approve(client, workspace, design)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "design_approve_not_offered",
        )
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            reply_to=question.id
        ).exists()
        assert _get(client, workspace, design).json()["status"] == "awaiting_approval"

    def test_a_stale_revision_is_refused(self, client, workspace, design, scheduled):
        question = _ask(design)
        seen = _get(client, workspace, design).json()["revision"]
        _edit(client, workspace, design, "remove", "tools", 0)

        response = _approve(client, workspace, design, seen)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "design_review_changed",
        )
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            reply_to=question.id
        ).exists()

    def test_a_second_approval_is_closed(self, client, workspace, design, scheduled):
        _ask(design)
        revision = _get(client, workspace, design).json()["revision"]
        _approve(client, workspace, design, revision)

        again = _approve(client, workspace, design, revision)

        assert (again.status_code, again.json()["error"]) == (
            409,
            "design_review_closed",
        )
        assert _get(client, workspace, design).json()["status"] == "approved"

    def test_a_new_question_starts_with_no_changes(
        self, client, workspace, design, scheduled
    ):
        _ask(design)
        _edit(client, workspace, design, "remove", "tools", 0)
        seen = _get(client, workspace, design).json()["revision"]
        _ask(design)

        view = _get(client, workspace, design).json()
        response = _approve(client, workspace, design, seen)

        assert view["edits"] == []
        assert response.json()["error"] == "design_review_changed"

    def test_open_dependencies_hold_the_approval(
        self, client, workspace, design, scheduled
    ):
        _ask(design, proposal={**PROPOSAL, "dependencies": ["Payments"]})

        response = _approve(client, workspace, design)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "design_dependencies_open",
        )


@pytest.mark.django_db
class TestChatAnswers:
    def test_a_change_in_the_chat_carries_the_page_changes(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design)
        _edit(client, workspace, design, "remove", "tools", 1)
        _edit(client, workspace, design, "edit", "rules", 1, "Over 500 needs a manager")
        _edit(client, workspace, design, "remove", "use_cases", 1)

        response = _reply(
            client, workspace, design, question, "Change something: add a spa"
        )

        assert response.status_code == 202, response.json()
        assert _answer(design, question).content == (
            "Change something: add a spa\n\n"
            "Also:\n"
            "- remove tool book_room\n"
            "- rule 2 now reads: Over 500 needs a manager\n"
            "- remove use case Cancel a booking"
        )
        assert _stored(design)["edits"] == []

    def test_a_retried_change_keeps_its_first_wording(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design)
        _edit(client, workspace, design, "remove", "tools", 1)
        first = _reply(client, workspace, design, question, "Add a spa")

        retried = _reply(client, workspace, design, question, "Add a spa")

        assert (first.status_code, retried.status_code) == (202, 202)
        assert "remove tool book_room" in _answer(design, question).content

    def test_a_raw_approval_is_refused_while_the_page_holds_changes(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design)
        _edit(client, workspace, design, "remove", "tools", 1)

        response = _reply(client, workspace, design, question, "Build this")

        assert (response.status_code, response.json()["error"]) == (
            409,
            "design_edits_pending",
        )
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            reply_to=question.id
        ).exists()
        assert len(_stored(design)["edits"]) == 1

    def test_a_raw_approval_without_changes_goes_through(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design)

        response = _reply(client, workspace, design, question, "Build this")

        assert response.status_code == 202
        assert _answer(design, question).content == "Build this"

    def test_a_client_cannot_send_changes_itself(
        self, client, workspace, design, scheduled
    ):
        question = _ask(design)

        response = _post(
            client,
            workspace,
            MESSAGES.format(design.id),
            {
                "content": "Build this",
                "client_request_id": "reply-1",
                "kind": "user_response",
                "reply_to": str(question.id),
                "payload": {"design_edits": {"edits": []}},
            },
        )

        assert response.status_code == 400


@pytest.mark.django_db
class TestContinue:
    def _parked(self, client, user, workspace, design):
        _ask(design)
        _edit(client, workspace, design, "remove", "tools", 1)
        _edit(client, workspace, design, "edit", "rules", 0, "Book listed hotels only")
        design.refresh_from_db()
        design.state = HostedHarnessJob.State.FAILED
        design.failure = {"code": "design_waiting"}
        design.save(update_fields=["state", "failure"])
        HostedHarnessConversation.no_workspace_objects.filter(job=design).update(
            latest_workspace_object_key="checkpoints/desk.tar.gz",
            blocking_input=None,
        )
        payload = harness_designs.continued_payload(user.organization, design)
        return _design_job(user, workspace, payload)

    def test_the_continued_design_keeps_the_changes_for_the_same_proposal(
        self, client, user, workspace, design, scheduled
    ):
        continued = self._parked(client, user, workspace, design)
        question = _ask(continued)

        view = _get(client, workspace, continued).json()
        approved = _approve(client, workspace, continued, view["revision"])

        assert [(e["op"], e["section"], e["index"]) for e in view["edits"]] == [
            ("remove", "tools", 1),
            ("edit", "rules", 0),
        ]
        assert approved.status_code == 200, approved.json()
        assert _answer(continued, question).payload["design_edits"]["edits"] == [
            {"op": "remove", "section": "tools", "index": 1},
            {
                "op": "edit",
                "section": "rules",
                "index": 0,
                "text": "Book listed hotels only",
            },
        ]

    def test_a_different_proposal_starts_clean(self, client, user, workspace, design):
        continued = self._parked(client, user, workspace, design)
        _ask(continued, offer=_offer(OTHER_DIGEST))

        assert _get(client, workspace, continued).json()["edits"] == []
