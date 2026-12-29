import copy
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from simulate.models import HostedHarnessConversationMessage, HostedHarnessJob
from simulate.services.harness_design_contract import (
    apply_edits_to_contract,
    build_proposal,
)
from simulate.services.harness_design_review import (
    AWAITING_APPROVAL,
    AWAITING_STAGE,
    DISCARD_REASON,
    _effective,
    _write,
    create_design_review,
    stored_review,
)
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_conversation import enqueue_message
from simulate.tests.test_harness_agent_creation import _body, gates  # noqa: F401
from simulate.tests.test_harness_provider import _v1_payload

CONTRACT = {
    "data_schema": {
        "BOOKINGS": {"type": "object", "properties": {"id": {}, "guest": {}}},
        "HOTELS": {"type": "object"},
    },
    "tools": [
        {"name": "check_otp", "args": ["phone"], "arg_types": {"phone": "text"}},
        {"name": "issue_refund", "args": ["amount"], "requires": ["check_otp"]},
        {
            "name": "notify",
            "args": ["refund_id"],
            "inputs_from": {"refund_id": "issue_refund.id"},
        },
        {"name": "find_hotels", "effects": "reads HOTELS"},
    ],
    "hard_constraints": [
        "Run check_otp before any refund",
        "Refunds over 25 need a manager",
    ],
    "real_use_cases": ["Refund a damaged item", "Cancel a booking", "Change address"],
}
URL = "/simulate/api/harness-environments/{}/design-review/"
APPROVED_KEY = "environment-contracts/org/env/approved.json"


@pytest.fixture
def client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


@pytest.fixture
def waiting(user, workspace):
    job, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=6),
        idempotency_key=uuid.uuid4().hex,
        workspace=workspace,
        state=HostedHarnessJob.State.RECEIVED,
    )
    create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)
    return job


@pytest.fixture
def stored_contracts():
    with (
        patch(
            "simulate.services.agent_contracts.read_contract",
            return_value=copy.deepcopy(CONTRACT),
        ),
        patch(
            "simulate.services.agent_contracts.store_environment_contract",
            return_value=APPROVED_KEY,
        ) as store,
    ):
        yield store


def _post(client, workspace, path, body=None):
    return client.post(
        path, body or {}, format="json", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )


def _get(client, workspace, path):
    return client.get(path, HTTP_X_WORKSPACE_ID=str(workspace.id))


def _approve(client, workspace, job, revision=None):
    if revision is None:
        revision = _get(client, workspace, URL.format(job.id)).json()["revision"]
    return _post(
        client, workspace, URL.format(job.id) + "approve/", {"revision": revision}
    )


def _undo(client, workspace, job, edit_id):
    return client.delete(
        URL.format(job.id) + f"edits/{edit_id}/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        format="json",
    )


def _reword(client, workspace, job, text):
    return _post(
        client,
        workspace,
        URL.format(job.id) + "edits/",
        {"op": "edit", "kind": "rule", "id": "rule-2", "text": text},
    )


def _remove_notify(client, workspace, job):
    return _post(
        client,
        workspace,
        URL.format(job.id) + "edits/",
        {"op": "remove", "kind": "tool", "id": "notify"},
    )


class TestProposal:
    def test_it_lists_tables_tools_rules_and_use_cases_with_sources(self):
        proposal = build_proposal(CONTRACT, 6)

        assert [table["name"] for table in proposal["tables"]] == ["BOOKINGS", "HOTELS"]
        assert proposal["tables"][0]["columns"] == ["guest", "id"]
        assert proposal["tools"][1]["requires"] == ["check_otp"]
        assert proposal["tools"][2]["inputs_from"] == {"refund_id": "issue_refund.id"}
        assert [rule["id"] for rule in proposal["rules"]] == ["rule-1", "rule-2"]
        assert {rule["source"] for rule in proposal["rules"]} == {"agent_prompt"}
        assert {tool["source"] for tool in proposal["tools"]} == {"agent_code"}
        assert len(proposal["use_cases"]) == 3

    @pytest.mark.parametrize(
        ("table", "columns"),
        [
            (
                {"fields": {"id": "TEXT", "state": "JSONB"}, "primary_key": ["id"]},
                ["id", "state"],
            ),
            (
                {"id": "TEXT", "offers": {"coupon": "INTEGER"}, "status": ["open"]},
                ["id", "offers", "status"],
            ),
            ({"type": "object"}, []),
        ],
    )
    def test_it_lists_the_declared_columns_of_a_table(self, table, columns):
        proposal = build_proposal({"data_schema": {"orders": table}}, 1)

        assert proposal["tables"][0]["columns"] == columns

    @pytest.mark.parametrize("kind", ["provider", "phone", "livekit"])
    def test_a_hosted_agents_tools_come_from_its_settings(self, kind):
        proposal = build_proposal(CONTRACT, 6, source_kind=kind)

        assert {tool["source"] for tool in proposal["tools"]} == {"agent_settings"}

    @pytest.mark.parametrize("kind", ["github", "archive", "remote", None])
    def test_a_read_agents_tools_come_from_its_code(self, kind):
        proposal = build_proposal(CONTRACT, 6, source_kind=kind)

        assert {tool["source"] for tool in proposal["tools"]} == {"agent_code"}

    def test_the_review_reads_the_source_kind_off_the_build(self):
        job = SimpleNamespace(
            payload={"source": {"kind": "provider"}},
            scenario_count=6,
            save=lambda **_: None,
        )

        create_design_review(job, SimpleNamespace(agent_version_id=None), CONTRACT)

        tools = stored_review(job)["proposal"]["tools"]
        assert {tool["source"] for tool in tools} == {"agent_settings"}

    def test_removing_a_use_case_spreads_its_scenarios_over_the_rest(self):
        proposal = build_proposal(CONTRACT, 6)

        view = _effective(
            proposal, [{"op": "remove", "kind": "use_case", "id": "use-case-3"}]
        )

        assert [case["planned_scenarios"] for case in view["use_cases"]] == [3, 3, 0]
        assert view["use_cases"][2]["removed"] is True

    def test_an_edited_rule_keeps_its_original(self):
        view = _effective(
            build_proposal(CONTRACT, 6),
            [{"op": "edit", "kind": "rule", "id": "rule-2", "text": "Over 50"}],
        )

        edited = view["rules"][1]
        assert (edited["text"], edited["edited"]) == ("Over 50", True)
        assert edited["original_text"] == "Refunds over 25 need a manager"
        assert edited["source"] == "your_change"


class TestEditedContract:
    def test_the_edits_apply_to_a_copy_and_leave_the_agents_contract_alone(self):
        before = copy.deepcopy(CONTRACT)
        edits = [
            {"op": "remove", "kind": "tool", "id": "notify"},
            {"op": "remove", "kind": "table", "id": "HOTELS"},
            {"op": "remove", "kind": "use_case", "id": "use-case-2"},
            {"op": "remove", "kind": "rule", "id": "rule-1"},
            {"op": "edit", "kind": "rule", "id": "rule-2", "text": "Over 50"},
        ]

        edited = apply_edits_to_contract(CONTRACT, edits)

        assert [tool["name"] for tool in edited["tools"]] == [
            "check_otp",
            "issue_refund",
            "find_hotels",
        ]
        assert list(edited["data_schema"]) == ["BOOKINGS"]
        assert edited["real_use_cases"] == ["Refund a damaged item", "Change address"]
        assert edited["hard_constraints"] == ["Over 50"]
        assert CONTRACT == before

    def test_what_the_review_took_out_is_recorded_for_the_build_to_read(self):
        contract = {**CONTRACT, "amendments": ["modality chat -> voice: asked"]}
        edits = [
            {"op": "remove", "kind": "use_case", "id": "use-case-2"},
            {"op": "remove", "kind": "rule", "id": "rule-1"},
            {"op": "edit", "kind": "rule", "id": "rule-2", "text": "Over 50"},
        ]

        edited = apply_edits_to_contract(contract, edits)

        assert edited["amendments"] == [
            "modality chat -> voice: asked",
            "use case removed - Cancel a booking: removed in the design review",
            "rule removed - Run check_otp before any refund: removed in the design "
            "review",
            "rule reworded - Refunds over 25 need a manager: reworded in the design "
            "review to: Over 50",
        ]

    def test_a_review_that_only_drops_a_tool_records_no_amendment(self):
        edited = apply_edits_to_contract(
            CONTRACT, [{"op": "remove", "kind": "tool", "id": "notify"}]
        )

        assert "amendments" not in edited


@pytest.mark.django_db
class TestReviewApi:
    def test_the_design_waits_on_the_environment_and_reads_back(
        self, client, workspace, waiting
    ):
        response = _get(client, workspace, URL.format(waiting.id))

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["environment_id"] == str(waiting.id)
        assert body["status"] == "awaiting_approval"
        assert body["scenario_count"] == 6
        assert len(body["tools"]) == 4
        waiting.refresh_from_db()
        assert waiting.current_stage == AWAITING_STAGE
        assert stored_review(waiting)["source_contract_key"] == ""

    def test_removing_a_tool_shows_the_tools_that_need_it(
        self, client, workspace, waiting
    ):
        response = _get(
            client, workspace, URL.format(waiting.id) + "impact/?kind=tool&id=check_otp"
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert [tool["name"] for tool in body["tools"]] == ["issue_refund", "notify"]
        assert body["tools"][0]["reason"] == "needs check_otp to run first"
        assert body["tools"][1]["reason"] == "takes its input from issue_refund"
        assert [rule["id"] for rule in body["rules"]] == ["rule-1"]
        assert body["use_cases"] == []

    def test_removing_a_tool_or_table_reports_matching_use_cases(
        self, client, workspace
    ):
        contract = copy.deepcopy(CONTRACT)
        contract["real_use_cases"] = [
            "Run check_otp before issuing a refund",
            "Look up available HOTELS for a guest",
            "Change address",
        ]
        job, _ = create_hosted_job(
            workspace.organization,
            _v1_payload(scenario_count=6),
            idempotency_key=uuid.uuid4().hex,
            workspace=workspace,
            state=HostedHarnessJob.State.RECEIVED,
        )
        create_design_review(job, SimpleNamespace(agent_version_id=None), contract)

        tool_resp = _get(
            client, workspace, URL.format(job.id) + "impact/?kind=tool&id=check_otp"
        )
        assert tool_resp.status_code == 200, tool_resp.content
        assert [uc["text"] for uc in tool_resp.json()["use_cases"]] == [
            "Run check_otp before issuing a refund"
        ]

        table_resp = _get(
            client, workspace, URL.format(job.id) + "impact/?kind=table&id=HOTELS"
        )
        assert table_resp.status_code == 200, table_resp.content
        assert [tool["name"] for tool in table_resp.json()["tools"]] == ["find_hotels"]
        assert [uc["text"] for uc in table_resp.json()["use_cases"]] == [
            "Look up available HOTELS for a guest"
        ]

    def test_edits_apply_and_undo(self, client, workspace, waiting):
        path = URL.format(waiting.id) + "edits/"

        _post(client, workspace, path, {"op": "remove", "kind": "tool", "id": "notify"})
        response = _post(
            client,
            workspace,
            path,
            {"op": "edit", "kind": "rule", "id": "rule-2", "text": "Over 50"},
        )
        assert response.status_code == 200, response.content
        edits = response.json()["edits"]
        assert [edit["op"] for edit in edits] == ["remove", "edit"]

        undone = _undo(client, workspace, waiting, edits[0]["edit_id"])
        assert undone.status_code == 200, undone.content
        assert [edit["op"] for edit in undone.json()["edits"]] == ["edit"]
        waiting.refresh_from_db()
        assert [edit["op"] for edit in stored_review(waiting)["edits"]] == ["edit"]

    def test_undo_in_one_tab_takes_back_its_own_change_after_another_tab_edits(
        self, client, workspace, waiting
    ):
        _reword(client, workspace, waiting, "Over 50")
        tab_a = _remove_notify(client, workspace, waiting).json()["edits"][-1]
        tab_b = _reword(client, workspace, waiting, "Over 75").json()["edits"][-1]

        undone = _undo(client, workspace, waiting, tab_a["edit_id"])

        assert undone.status_code == 200, undone.content
        body = undone.json()
        assert [edit["edit_id"] for edit in body["edits"]] == [tab_b["edit_id"]]
        assert not next(t for t in body["tools"] if t["id"] == "notify")["removed"]
        assert next(r for r in body["rules"] if r["id"] == "rule-2")["text"] == (
            "Over 75"
        )

    def test_undoing_a_change_already_undone_or_replaced_is_refused(
        self, client, workspace, waiting
    ):
        replaced = _reword(client, workspace, waiting, "Over 50").json()["edits"][-1]
        removed = _remove_notify(client, workspace, waiting).json()["edits"][-1]
        _reword(client, workspace, waiting, "Over 75")
        assert _undo(client, workspace, waiting, removed["edit_id"]).status_code == 200

        for gone in (removed, replaced):
            response = _undo(client, workspace, waiting, gone["edit_id"])

            assert response.status_code == 409, response.content
            assert response.json()["error"] == "design_edit_gone"
            assert response.json()["message"] == (
                "This change was already undone or replaced"
            )
        waiting.refresh_from_db()
        assert [edit["text"] for edit in stored_review(waiting)["edits"]] == ["Over 75"]

    def test_a_change_stored_without_an_id_can_still_be_undone(
        self, client, workspace, waiting
    ):
        legacy = [
            {"op": "remove", "kind": "tool", "id": tool, "by": "", "at": at}
            for tool, at in (
                ("notify", "2026-11-01T10:00:00+00:00"),
                ("find_hotels", "2026-11-01T10:01:00+00:00"),
            )
        ]
        _write(waiting, {**stored_review(waiting), "edits": legacy})
        waiting.save(update_fields=["payload", "updated_at"])

        first = _get(client, workspace, URL.format(waiting.id)).json()["edits"]
        again = _get(client, workspace, URL.format(waiting.id)).json()["edits"]
        assert [edit["edit_id"] for edit in first] == [
            edit["edit_id"] for edit in again
        ]
        assert len({edit["edit_id"] for edit in first}) == 2

        undone = _undo(client, workspace, waiting, first[0]["edit_id"])

        assert undone.status_code == 200, undone.content
        assert [edit["id"] for edit in undone.json()["edits"]] == ["find_hotels"]
        assert undone.json()["edits"][0]["edit_id"] == first[1]["edit_id"]

    @pytest.mark.parametrize(
        "edit, code",
        [
            (
                {"op": "edit", "kind": "tool", "id": "notify", "text": "x"},
                "design_edit_invalid",
            ),
            ({"op": "remove", "kind": "tool", "id": "nope"}, "design_item_not_found"),
        ],
    )
    def test_edits_that_cannot_apply_are_refused(
        self, client, workspace, waiting, edit, code
    ):
        response = _post(client, workspace, URL.format(waiting.id) + "edits/", edit)

        assert response.json()["error"] == code

    def test_adding_a_rule_is_recorded_and_adding_other_kinds_is_refused(
        self, client, workspace, waiting
    ):
        response = _post(
            client,
            workspace,
            URL.format(waiting.id) + "edits/",
            {"op": "add", "kind": "rule", "text": "Be kind"},
        )

        assert response.status_code == 200, response.content
        waiting.refresh_from_db()
        edits = stored_review(waiting)["edits"]
        assert len(edits) == 1
        assert edits[0]["op"] == "add"
        assert edits[0]["kind"] == "rule"
        assert edits[0]["text"] == "Be kind"

        bad = _post(
            client,
            workspace,
            URL.format(waiting.id) + "edits/",
            {"op": "add", "kind": "table", "id": "table-new", "text": "Extra"},
        )
        assert bad.status_code == 400, bad.content
        waiting.refresh_from_db()
        assert len(stored_review(waiting)["edits"]) == 1

    def test_the_last_use_case_cannot_be_removed(self, client, workspace, waiting):
        path = URL.format(waiting.id) + "edits/"
        for case in ("use-case-1", "use-case-2"):
            _post(
                client,
                workspace,
                path,
                {"op": "remove", "kind": "use_case", "id": case},
            )

        response = _post(
            client,
            workspace,
            path,
            {"op": "remove", "kind": "use_case", "id": "use-case-3"},
        )

        assert response.status_code == 422
        assert response.json()["error"] == "design_keep_one_use_case"

    def test_approving_starts_the_build_once(
        self, client, user, workspace, waiting, stored_contracts
    ):
        with patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start:
            response = _approve(client, workspace, waiting)
            again = _approve(client, workspace, waiting)

        assert response.status_code == 200, response.content
        assert response.json()["status"] == "approved"
        start.assert_called_once()
        waiting.refresh_from_db()
        assert waiting.state == HostedHarnessJob.State.QUEUED
        assert stored_review(waiting)["approved_by"]["id"] == str(user.pk)
        assert stored_review(waiting)["approved_contract_key"] == ""
        stored_contracts.assert_not_called()
        assert again.status_code == 409
        assert again.json()["error"] == "design_review_closed"

    @pytest.mark.parametrize(
        ("configured", "error"),
        [
            ("", "public_base_url_missing"),
            ("http://platform.example", "public_base_url_invalid"),
            ("https:///callback", "public_base_url_invalid"),
        ],
    )
    def test_approving_is_refused_without_an_https_public_url(
        self, client, workspace, waiting, stored_contracts, settings, configured, error
    ):
        settings.HARNESS_PUBLIC_BASE_URL = configured

        with patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start:
            response = _approve(client, workspace, waiting)

        assert response.status_code == 400
        assert response.json()["error"] == error
        start.assert_not_called()
        waiting.refresh_from_db()
        assert waiting.state == HostedHarnessJob.State.RECEIVED
        assert stored_review(waiting)["status"] == AWAITING_APPROVAL

    def test_approving_calls_back_on_the_configured_url_not_the_request_host(
        self, client, workspace, waiting, stored_contracts, settings
    ):
        settings.ALLOWED_HOSTS = ["testserver", "other.example"]
        settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example/"
        revision = _get(client, workspace, URL.format(waiting.id)).json()["revision"]

        with patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start:
            response = client.post(
                URL.format(waiting.id) + "approve/",
                {"revision": revision},
                format="json",
                HTTP_HOST="other.example",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )

        assert response.status_code == 200, response.content
        start.assert_called_once()
        assert start.call_args.args[1] == "https://platform.example"

    def test_approving_with_edits_stores_the_edited_design(
        self, client, workspace, waiting, stored_contracts
    ):
        _post(
            client,
            workspace,
            URL.format(waiting.id) + "edits/",
            {"op": "remove", "kind": "tool", "id": "notify"},
        )
        with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
            response = _approve(client, workspace, waiting)

        assert response.status_code == 200, response.content
        waiting.refresh_from_db()
        assert stored_review(waiting)["approved_contract_key"] == APPROVED_KEY
        stored = stored_contracts.call_args.kwargs["contract"]
        assert [tool["name"] for tool in stored["tools"]] == [
            "check_otp",
            "issue_refund",
            "find_hotels",
        ]

    def test_approving_a_design_that_changed_since_it_was_read_is_refused(
        self, client, workspace, waiting, stored_contracts
    ):
        shown = _get(client, workspace, URL.format(waiting.id)).json()["revision"]
        _remove_notify(client, workspace, waiting)

        with patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start:
            stale = _approve(client, workspace, waiting, shown)
            fresh = _approve(client, workspace, waiting)

        assert stale.status_code == 409
        assert stale.json()["error"] == "design_review_changed"
        assert fresh.status_code == 200, fresh.content
        start.assert_called_once()

    def test_approving_the_design_someone_already_approved_says_approved(
        self, client, workspace, waiting, stored_contracts
    ):
        shown = _get(client, workspace, URL.format(waiting.id)).json()["revision"]

        with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
            first = _approve(client, workspace, waiting, shown)
            second = _approve(client, workspace, waiting, shown)

        assert first.status_code == 200, first.content
        assert second.status_code == 409
        assert second.json()["error"] == "design_review_closed"

    def test_approving_an_older_design_after_another_was_approved_says_changed(
        self, client, workspace, waiting, stored_contracts
    ):
        shown = _get(client, workspace, URL.format(waiting.id)).json()["revision"]
        _remove_notify(client, workspace, waiting)

        with patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start:
            approved = _approve(client, workspace, waiting)
            stale = _approve(client, workspace, waiting, shown)

        assert approved.status_code == 200, approved.content
        assert stale.status_code == 409
        assert stale.json()["error"] == "design_review_changed"
        assert "different version" in stale.json()["message"]
        start.assert_called_once()

    def test_approving_without_the_revision_on_screen_is_refused(
        self, client, workspace, waiting
    ):
        response = _post(client, workspace, URL.format(waiting.id) + "approve/")

        assert response.status_code == 400
        waiting.refresh_from_db()
        assert waiting.state == HostedHarnessJob.State.RECEIVED

    def test_a_build_that_cannot_start_stays_waiting(
        self, client, workspace, waiting, stored_contracts
    ):
        with patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("temporal down"),
        ):
            response = _approve(client, workspace, waiting)

        assert response.status_code == 503
        waiting.refresh_from_db()
        assert waiting.state == HostedHarnessJob.State.RECEIVED
        assert waiting.current_stage == AWAITING_STAGE
        review = stored_review(waiting)
        assert (review["status"], review["approved_by"]) == (AWAITING_APPROVAL, None)

    def test_discarding_builds_nothing_and_removes_the_environment(
        self, client, workspace, waiting
    ):
        response = _post(client, workspace, URL.format(waiting.id) + "discard/")

        assert response.status_code == 200, response.content
        waiting.refresh_from_db()
        assert (waiting.state, waiting.deleted, waiting.cancel_reason) == (
            HostedHarnessJob.State.CANCELED,
            True,
            DISCARD_REASON,
        )
        assert _get(client, workspace, URL.format(waiting.id)).status_code == 404

    def test_the_job_read_carries_the_designs_status_and_not_the_design(self, waiting):
        from simulate.services.harness_provider import serialize_job

        review = serialize_job(waiting)["job"]["metadata"]["design_review"]

        assert review == {
            "status": AWAITING_APPROVAL,
            "created_at": stored_review(waiting)["created_at"],
            "approved_at": None,
        }

    def test_the_builder_chat_refuses_a_message_while_the_design_waits(self, waiting):
        with pytest.raises(HostedHarnessError) as refused:
            enqueue_message(
                waiting, content="add a refunds table", client_request_id="r1"
            )

        assert refused.value.code == "design_review_pending"
        assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job=waiting
        ).exists()


@pytest.mark.django_db
def test_a_build_from_an_agent_waits_for_approval(
    client,
    user,
    workspace,
    gates,  # noqa: F811
    settings,
):
    settings.HARNESS_DESIGN_REVIEW_ENABLED = True
    settings.HARNESS_VERSIONING_ENABLED = False
    runtime = SimpleNamespace(
        agent_version_id=None,
        agent_definition_id=None,
        source_kind="github",
        credential_names=[],
        credential_fingerprints={},
    )
    with (
        patch(
            "simulate.services.harness_provider._connected_build_runtime",
            return_value=runtime,
        ),
        patch(
            "simulate.services.harness_provider._connected_build_source",
            side_effect=lambda _runtime, payload: payload["source"],
        ),
        patch(
            "simulate.services.harness_design_review.review_contract_for",
            return_value=CONTRACT,
        ),
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            _body(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202, response.content
    job = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job"]["job_id"])
    assert (job.state, job.current_stage) == (
        HostedHarnessJob.State.RECEIVED,
        AWAITING_STAGE,
    )
    assert stored_review(job)["status"] == AWAITING_APPROVAL
    gates.start.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "selection",
    [{}, {"document_ids": [], "knowledge_base": []}],
    ids=["no-keys", "all-empty"],
)
def test_a_build_with_an_empty_source_choice_is_refused(
    selection,
    client,
    user,
    workspace,
    gates,  # noqa: F811
    settings,
):
    settings.HARNESS_DESIGN_REVIEW_ENABLED = True
    settings.HARNESS_VERSIONING_ENABLED = False
    with patch("simulate.services.harness_source_reviews.create_review") as create:
        response = client.post(
            "/simulate/api/harness-jobs/",
            {**_body(), "source_selection": selection},
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 422, response.content
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    create.assert_not_called()
    gates.start.assert_not_called()


@pytest.mark.django_db
def test_a_build_with_chosen_sources_reads_its_agent_and_its_sources_at_once(
    client,
    user,
    workspace,
    gates,  # noqa: F811
    settings,
):
    settings.HARNESS_DESIGN_REVIEW_ENABLED = True
    settings.HARNESS_VERSIONING_ENABLED = False
    runtime = SimpleNamespace(
        agent_version_id=None,
        agent_definition_id=None,
        source_kind="github",
        credential_names=[],
        credential_fingerprints={},
    )
    document_id = str(uuid.uuid4())
    body = {**_body(), "source_selection": {"document_ids": [document_id]}}
    with (
        patch(
            "simulate.services.harness_provider._connected_build_runtime",
            return_value=runtime,
        ),
        patch(
            "simulate.services.harness_provider._connected_build_source",
            side_effect=lambda _runtime, payload: payload["source"],
        ),
        patch(
            "simulate.services.harness_design_review.review_contract_for",
            return_value=CONTRACT,
        ),
        patch("simulate.services.harness_source_reviews.create_review") as create,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 202, response.content
    job = HostedHarnessJob.no_workspace_objects.get(id=response.json()["job"]["job_id"])
    assert (job.state, job.current_stage) == (
        HostedHarnessJob.State.RECEIVED,
        AWAITING_STAGE,
    )
    assert stored_review(job)["status"] == AWAITING_APPROVAL
    assert job.payload["metadata"]["build_source_selection"]["document_ids"] == [
        document_id
    ]
    create.assert_called_once()
    assert create.call_args.kwargs["scope"] == {"kind": "build_job", "id": str(job.id)}
    assert [str(one) for one in create.call_args.kwargs["document_ids"]] == [
        document_id
    ]
    gates.start.assert_not_called()


def test_removed_tool_is_not_left_required_by_other_tools():
    edited = apply_edits_to_contract(
        copy.deepcopy(CONTRACT),
        [{"op": "remove", "kind": "tool", "id": "check_otp"}],
    )
    names = {tool["name"] for tool in edited["tools"]}
    assert "check_otp" not in names
    dangling = [
        tool["name"]
        for tool in edited["tools"]
        if set(tool.get("requires") or []) - names
    ]
    assert dangling == []


def test_removed_tool_is_not_left_as_another_tools_input_source():
    edited = apply_edits_to_contract(
        copy.deepcopy(CONTRACT),
        [{"op": "remove", "kind": "tool", "id": "issue_refund"}],
    )
    notify = next(tool for tool in edited["tools"] if tool["name"] == "notify")
    assert not notify["inputs_from"]


@pytest.mark.django_db
def test_approve_checks_the_authoring_allowance(
    client, waiting, workspace, stored_contracts
):
    refusal = HostedHarnessError("usage_limit", "Out of allowance", status_code=402)
    with (
        patch(
            "simulate.services.harness_usage.require_harness_authoring",
            side_effect=refusal,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
    ):
        response = _approve(client, workspace, waiting)
    assert response.status_code == 402
    start.assert_not_called()
    waiting.refresh_from_db()
    assert waiting.state == HostedHarnessJob.State.RECEIVED


def test_build_proposal_detects_untestable_rules_for_unsupported_tools():
    contract = {
        **copy.deepcopy(CONTRACT),
        "tools": [
            *copy.deepcopy(CONTRACT["tools"]),
            {"name": "charge_stripe", "args": ["amount"]},
        ],
        "dependencies": [
            {
                "name": "stripe",
                "engine": "https",
                "reached": {"url": "https://api.stripe.com"},
                "used_by": ["charge_stripe"],
            }
        ],
        "hard_constraints": [
            "Run check_otp before any refund",
            "Always call charge_stripe with idempotency key",
        ],
    }
    with patch(
        "simulate.services.harness_versioning.versions.actors_enabled",
        return_value=True,
    ):
        proposal = build_proposal(contract, 4)

    untestable = proposal["untestable_rules"]
    by_id = {one["id"]: one for one in untestable}
    assert "rule-1" not in by_id
    assert by_id["rule-2"]["reason"] == "References unsupported tool charge_stripe"


@pytest.mark.django_db
def test_design_review_surfaces_untestable_rules_when_tool_removed_or_stage_output_present(
    client, waiting, workspace
):
    response = _post(
        client,
        workspace,
        URL.format(waiting.id) + "edits/",
        {"op": "remove", "kind": "tool", "id": "check_otp"},
    )
    assert response.status_code == 200
    untestable = response.json()["untestable_rules"]
    assert any(
        one["id"] == "rule-1" and one["reason"] == "References removed tool check_otp"
        for one in untestable
    )

    waiting.refresh_from_db()
    waiting.stage_outputs = [
        {
            "kind": "world",
            "data": {
                "untestable_rules": [
                    {
                        "id": "rule-2",
                        "text": "Refunds over 25 need a manager",
                        "reason": "No manager actor in test world",
                    }
                ]
            },
        }
    ]
    waiting.save(update_fields=["stage_outputs"])

    doc = _get(client, workspace, URL.format(waiting.id)).json()
    by_id = {one["id"]: one for one in doc["untestable_rules"]}
    assert by_id["rule-1"]["reason"] == "References removed tool check_otp"
    assert by_id["rule-2"]["reason"] == "No manager actor in test world"


@pytest.mark.django_db
def test_contract_section_uses_heuristic_pre_build_and_runtime_only_post_build(waiting):
    from simulate.services.harness_environment import _contract_untestable_rules

    contract = {
        **copy.deepcopy(CONTRACT),
        "dependencies": [
            {
                "name": "twilio",
                "engine": "https",
                "reached": {"url": "https://api.twilio.com"},
                "used_by": ["check_otp"],
            }
        ],
    }

    # Pre-build (no environment stage output): heuristic detects unsupported tool.
    waiting.stage_outputs = []
    assert _contract_untestable_rules(waiting, contract) == [
        {
            "id": "rule-1",
            "text": "Run check_otp before any refund",
            "reason": "References unsupported tool check_otp",
        }
    ]

    # Post-build (environment stage output exists): uses ALK's runtime list only,
    # so rule-1 covered by ALK's build is NOT re-flagged by the heuristic.
    waiting.stage_outputs = [
        {
            "kind": "environment",
            "data": {
                "untestable_rules": [
                    {
                        "text": "Refunds over 25 need a manager",
                        "reason": "Channel cannot simulate manager approval",
                    }
                ]
            },
        }
    ]
    assert _contract_untestable_rules(waiting, contract) == [
        {
            "id": "rule-2",
            "text": "Refunds over 25 need a manager",
            "reason": "Channel cannot simulate manager approval",
        }
    ]

    # Post-build with empty ALK untestable_rules: returns [] rather than heuristic hits.
    waiting.stage_outputs = [{"kind": "environment", "data": {"untestable_rules": []}}]
    assert _contract_untestable_rules(waiting, contract) == []


def test_extract_runtime_untestable_rules_handles_missing_stage_outputs():
    from simulate.services.harness_design_review import extract_runtime_untestable_rules

    assert extract_runtime_untestable_rules(SimpleNamespace()) == []


def test_normalize_untestable_rule_honors_rule_id():
    from simulate.services.harness_design_contract import normalize_untestable_rule

    entry = normalize_untestable_rule(
        {"rule_id": "rule-1", "reason": "No channel support"},
        {"rule-1": {"id": "rule-1", "text": "Greet the caller."}},
        {},
    )
    assert entry == {
        "id": "rule-1",
        "text": "Greet the caller.",
        "reason": "No channel support",
    }


def test_merge_untestable_rules_preserves_explicit_reason_and_drops_stale_tool_reason():
    from simulate.services.harness_design_review import _merge_untestable_rules

    proposal = {
        "rules": [
            {"id": "rule-1", "text": "Call charge_stripe and escalate to human"},
        ],
        "tools": [{"id": "charge_stripe", "name": "charge_stripe", "removed": False}],
        "tables": [],
        "unsupported": [{"tool": "charge_stripe", "reaches": ["stripe"]}],
        "untestable_rules": [
            {
                "id": "rule-1",
                "text": "Call charge_stripe and escalate to human",
                "reason": (
                    "References unsupported tool charge_stripe; "
                    "Requires live human agent handoff"
                ),
            }
        ],
    }

    # Rewording the rule to remove the tool mention drops the stale tool reason
    # while keeping the explicit reason.
    reworded_view = _effective(
        proposal,
        [
            {
                "op": "edit",
                "kind": "rule",
                "id": "rule-1",
                "text": "Never share passwords",
            }
        ],
    )
    merged_reworded = _merge_untestable_rules(reworded_view, [])
    assert merged_reworded == [
        {
            "id": "rule-1",
            "text": "Never share passwords",
            "reason": "Requires live human agent handoff",
            "removed": False,
        }
    ]

    # Removing the unsupported tool replaces "unsupported" with "removed"
    # without duplicating the old "unsupported" reason.
    removed_tool_view = _effective(
        proposal,
        [{"op": "remove", "kind": "tool", "id": "charge_stripe"}],
    )
    merged_removed = _merge_untestable_rules(removed_tool_view, [])
    assert merged_removed == [
        {
            "id": "rule-1",
            "text": "Call charge_stripe and escalate to human",
            "reason": "Requires live human agent handoff; References removed tool charge_stripe",
            "removed": False,
        }
    ]


@pytest.mark.django_db
def test_alk_hash_rule_id_maps_to_platform_rule_id_without_duplication(waiting):
    from simulate.services.harness_design_review import (
        _merge_untestable_rules,
        extract_runtime_untestable_rules,
    )
    from simulate.services.harness_environment import _contract_untestable_rules

    rule_text = "Run check_otp before any refund"
    waiting.stage_outputs = [
        {
            "kind": "environment",
            "data": {
                "untestable_rules": [
                    {
                        "rule_id": "rule-0123456789ab",
                        "rule": rule_text,
                        "reason": "No OTP channel in test world",
                    }
                ]
            },
        }
    ]
    contract = {
        **copy.deepcopy(CONTRACT),
        "dependencies": [
            {
                "name": "twilio",
                "engine": "https",
                "reached": {"url": "https://api.twilio.com"},
                "used_by": ["check_otp"],
            }
        ],
    }

    # Contract section: post-build with environment stage output uses ALK's
    # runtime entry only (resolving hash id to rule-1) without merging heuristics.
    contract_entries = _contract_untestable_rules(waiting, contract)
    assert contract_entries == [
        {
            "id": "rule-1",
            "text": rule_text,
            "reason": "No OTP channel in test world",
        }
    ]

    # Design review: runtime extraction + merge must also resolve to rule-1 once.
    view = {
        "rules": [{"id": "rule-1", "text": rule_text, "removed": False}],
        "tools": [{"id": "check_otp", "name": "check_otp", "removed": False}],
        "tables": [],
        "unsupported": [{"tool": "check_otp", "reaches": ["twilio"]}],
        "untestable_rules": [],
    }
    runtime = extract_runtime_untestable_rules(waiting, view["rules"])
    assert runtime == [
        {
            "id": "rule-1",
            "text": rule_text,
            "reason": "No OTP channel in test world",
        }
    ]
    assert _merge_untestable_rules(view, runtime) == [
        {
            "id": "rule-1",
            "text": rule_text,
            "reason": "References unsupported tool check_otp; No OTP channel in test world",
            "removed": False,
        }
    ]
