"""A Viewer has chats of their own, and Falcon changes and starts nothing for them.

They could not even start one: creating a chat was refused as a write to the
workspace, and the app said "Couldn't send your message. Try again."
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from accounts.authentication import _is_annotation_queue_role_scoped_write_path
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from ai_tools.registry import registry as tool_registry
from ee.agent_runtime.tool_effects import effect_of
from ee.falcon_ai.change_confirmation import has_question
from ee.falcon_ai.models import Conversation, FalconMemory, Message, Skill
from ee.falcon_ai.read_only_role import (
    ROLE_NOTE,
    ROLE_REFUSAL,
    reading_tools,
    role_refusal,
)
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    READ,
    WRITE,
    ConnectorTool,
    Tool,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    generated,
    text,
)
from ee.falcon_ai.tests.test_native_tool_access_gate import interactive_context
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
    sent,
)
from ee.falcon_ai.tests.test_workspace_scope import execute
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import FeatureUnavailable
from tfc.tests.sign_in import sign_in

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.parametrize("scope_state", ["absent"], indirect=True),
]


class NotInPlan(FeatureUnavailable):
    def __init__(self, *args, **kwargs):
        super().__init__("not_in_this_plan")


def make_viewer(state) -> None:
    OrganizationMembership._base_manager.filter(pk=state.membership.pk).update(
        role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER
    )
    WorkspaceMembership._base_manager.update_or_create(
        user=state.member,
        workspace=state.private,
        defaults={
            "organization_membership": state.membership,
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "is_active": True,
        },
    )
    type(state.member).objects.filter(pk=state.member.pk).update(
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY
    )
    state.member.refresh_from_db()
    assert state.member.can_access_workspace(state.private)
    assert not state.member.can_write_to_workspace(state.private)


@pytest.fixture
def viewer(scope_no_egress, scope_state, licensed_features):  # noqa: F811
    make_viewer(scope_state)
    return scope_state


@pytest.fixture
def browser(viewer):
    """The Viewer's signed-in API client: the real authentication, no forced user."""
    return sign_in(viewer.member, workspace=viewer.private)


# ── The direct API ────────────────────────────────────────────────────────────


def test_a_viewer_has_chats_of_their_own(browser, viewer):
    url = "/falcon-ai/conversations/"
    made = browser.post(url, {"title": "Slow traces"}, format="json")
    assert made.status_code == 201, made.content
    chat_id = made.json()["result"]["id"]
    row = Conversation._base_manager.get(pk=chat_id)
    assert (row.user_id, row.workspace_id) == (viewer.member.pk, viewer.private.pk)
    assert [c["id"] for c in browser.get(url).json()["results"]] == [chat_id]

    reply = Message._base_manager.create(
        conversation=row, role="assistant", content="Two."
    )
    voted = browser.post(
        f"/falcon-ai/messages/{reply.pk}/feedback/",
        {"feedback": "thumbs_up"},
        format="json",
    )
    assert voted.status_code == 200, voted.content
    one = f"{url}{chat_id}/"
    renamed = browser.patch(one, {"title": "Traces"}, format="json")
    assert renamed.status_code == 200, renamed.content
    assert browser.delete(one).status_code == 204
    assert browser.get(one).status_code == 404


def test_a_viewer_reaches_no_chat_of_others(browser, viewer):
    theirs = Conversation._base_manager.create(
        user=viewer.owner, organization=viewer.org, workspace=viewer.private
    )
    one = f"/falcon-ai/conversations/{theirs.pk}/"
    assert browser.get(one).status_code == 404
    assert browser.patch(one, {"title": "x"}, format="json").status_code == 404
    assert browser.delete(one).status_code == 404
    theirs.refresh_from_db()
    assert not theirs.deleted


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/falcon-ai/skills/", {"name": "x", "instructions": "y"}),
        ("post", "/falcon-ai/memory/", {"key": "a", "value": "b"}),
        ("post", "/falcon-ai/mcp-connectors/", {"name": "x"}),
        ("post", "/falcon-ai/quick-analysis/", {"prompt": "x"}),
        ("patch", "/falcon-ai/skills/{id}/", {"name": "x"}),
        ("delete", "/falcon-ai/skills/{id}/", None),
        ("delete", "/falcon-ai/memory/{id}/", None),
        ("delete", "/falcon-ai/mcp-connectors/{id}/", None),
    ],
)
def test_what_others_share_stays_closed_to_a_viewer(
    browser, viewer, method, path, body
):
    before = (Skill._base_manager.count(), FalconMemory._base_manager.count())
    answer = getattr(browser, method)(
        path.replace("{id}", str(viewer.hidden.pk)), body, format="json"
    )
    assert answer.status_code == 403, answer.content
    assert (Skill._base_manager.count(), FalconMemory._base_manager.count()) == before


# ── Every tool there is ───────────────────────────────────────────────────────


LABELLING = {"submit_annotation", "complete_annotation_item"}


def changing_tools():
    return [tool for tool in tool_registry.list_all() if effect_of(tool) != "read"]


def test_no_tool_that_changes_or_spends_runs_for_a_viewer(viewer):
    context = interactive_context(viewer.member, viewer.org, viewer.private)
    tools = changing_tools()
    names = {tool.name for tool in tools}
    assert {
        "create_dataset",
        "delete_datasets",
        "run_experiment" if "run_experiment" in names else "create_experiment",
        "evaluate_with_agent",
        "update_user_role",
        "invite_users",
        "revoke_api_key",
        "create_workspace",
        "run_environment",
    } <= names
    # It reads, but asks a model of its own, which nobody books.
    tools.append(tool_registry.get("explore_trace_legacy"))
    for tool in tools:
        if tool.name in ("save_memory", "delete_memory"):
            continue  # test_memory_write_access.py
        if tool.name in LABELLING:
            continue  # Their view decides, see below.
        with patch.object(
            type(tool), "run", side_effect=AssertionError(f"{tool.name} ran")
        ):
            result = execute(context, tool, {})
        assert result.is_error, tool.name
        assert result.content.endswith(ROLE_REFUSAL), tool.name


def test_the_role_counts_when_the_tool_starts(scope_no_egress, scope_state):  # noqa: F811
    """Made a Viewer in the middle of a turn, with the rights of its start cached."""
    state = scope_state
    WorkspaceMembership._base_manager.create(
        user=state.member,
        workspace=state.private,
        organization_membership=state.membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    context = interactive_context(state.member, state.org, state.private)
    tool = Tool("create_workspace", "made")
    assert execute(context, tool, {}).content == "made"
    make_viewer(state)
    context.user = type(state.member).objects.get(pk=state.member.pk)
    assert execute(context, tool, {}).content.endswith(ROLE_REFUSAL)
    assert len(tool.ran) == 1


def test_a_background_run_is_no_persons_chat(viewer):
    context = interactive_context(viewer.member, viewer.org, viewer.private)
    context.interactive_falcon_socket = False
    tool = Tool("submit_trace_finding", "kept")
    assert execute(context, tool, {}).content == "kept"


# ── Labelling, which the role in the queue decides ────────────────────────────


def queue_item(state, number: int, *, seat: bool):
    """An item of an active queue, and what it takes to label it."""
    label = AnnotationsLabels.objects.create(
        name=f"Note {number}",
        type=AnnotationTypeChoices.TEXT.value,
        settings={"min_length": 1, "max_length": 200, "placeholder": "x"},
        organization=state.org,
        workspace=state.private,
    )
    queue = AnnotationQueue.objects.create(
        name=f"Queue {number}",
        organization=state.org,
        workspace=state.private,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        created_by=state.owner,
        auto_assign=True,
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label)
    if seat:
        AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=state.member,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
    item = QueueItem.objects.create(
        queue=queue,
        organization=state.org,
        workspace=state.private,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=Row.objects.create(dataset=state.hidden, order=number),
    )
    labels = [{"label_id": str(label.pk), "value": {"text": "good"}}]
    return item, labels


def scores() -> int:
    return Score._base_manager.count()


def test_only_the_tools_of_a_queues_annotators_are_left_to_their_view(viewer):
    """The product's own list of writes that the role in the queue decides. A new tool on
    one of these routes has to be looked at before a Viewer gets it."""
    decided_there = {
        tool.name
        for tool in changing_tools()
        if getattr(tool, "generated", None)
        and _is_annotation_queue_role_scoped_write_path(tool.generated.request["path"])
    }
    assert decided_there == LABELLING
    offered = {tool.name for tool in reading_tools(tool_registry.list_all())}
    assert offered & {tool.name for tool in changing_tools()} == LABELLING
    # By what the tool is, and not by its name alone.
    for name in LABELLING:
        app = ConnectorTool(name, annotations=WRITE)
        assert reading_tools([app, Tool(name, "done")]) == []
        context = interactive_context(viewer.member, viewer.org, viewer.private)
        assert role_refusal(app, context).content.endswith(ROLE_REFUSAL)


def test_a_viewer_with_a_seat_labels(viewer):
    context = interactive_context(viewer.member, viewer.org, viewer.private)
    item, labels = queue_item(viewer, 1, seat=True)
    here = {"queue_id": str(item.queue_id), "id": str(item.pk)}
    submit = tool_registry.get("submit_annotation")
    assert not execute(context, submit, {**here, "annotations": labels}).is_error
    assert scores() == 1
    complete = tool_registry.get("complete_annotation_item")
    assert not execute(context, complete, here).is_error
    item.refresh_from_db()
    assert item.status == QueueItemStatus.COMPLETED.value


def test_a_viewer_without_a_seat_is_refused_by_the_view(viewer):
    context = interactive_context(viewer.member, viewer.org, viewer.private)
    item, labels = queue_item(viewer, 1, seat=False)
    here = {"queue_id": str(item.queue_id), "id": str(item.pk)}
    submit = tool_registry.get("submit_annotation")
    refused = execute(context, submit, {**here, "annotations": labels})
    assert refused.is_error
    assert "Only queue annotators or managers can annotate items." in refused.content
    complete = tool_registry.get("complete_annotation_item")
    assert execute(context, complete, here).is_error
    item.refresh_from_db()
    assert (scores(), item.status) == (0, QueueItemStatus.PENDING.value)


def test_somebody_elses_label_opens_nothing_for_a_viewer_without_a_seat(viewer):
    """An item that others have labelled, and that only waits to be completed."""
    item, _ = queue_item(viewer, 1, seat=False)
    label = item.queue.queue_labels.get().label
    Score.objects.create(
        source_type=item.source_type,
        dataset_row_id=item.dataset_row_id,
        queue_item=item,
        label=label,
        annotator=viewer.owner,
        value={"text": "good"},
        organization=viewer.org,
        workspace=viewer.private,
    )
    context = interactive_context(viewer.member, viewer.org, viewer.private)
    here = {"queue_id": str(item.queue_id), "id": str(item.pk)}
    complete = tool_registry.get("complete_annotation_item")
    assert execute(context, complete, here).is_error
    item.refresh_from_db()
    assert item.status == QueueItemStatus.PENDING.value


@pytest.mark.parametrize("seat", ["kept", "never", "lost after the label"])
def test_falcon_gives_a_viewer_what_the_api_gives(viewer, browser, seat):
    """No more and no less, whatever the view comes to decide."""
    context = interactive_context(viewer.member, viewer.org, viewer.private)
    got = []
    for number, way in enumerate(("api", "falcon"), start=1):
        item, labels = queue_item(viewer, number, seat=seat != "never")
        here = {"queue_id": str(item.queue_id), "id": str(item.pk)}
        url = f"/model-hub/annotation-queues/{item.queue_id}/items/{item.pk}"

        def act(name, path, body, way=way, here=here, url=url):
            if way == "falcon":
                tool = tool_registry.get(name)
                return not execute(context, tool, {**here, **body}).is_error
            answer = browser.post(f"{url}/{path}/", body, format="json")
            return answer.status_code == 200

        before = scores()
        done = [act("submit_annotation", "annotations/submit", {"annotations": labels})]
        if seat == "lost after the label":
            AnnotationQueueAnnotator.objects.filter(queue=item.queue).delete()
            change = [{**labels[0], "value": {"text": "bad"}}]
            done.append(
                act("submit_annotation", "annotations/submit", {"annotations": change})
            )
            assert done == [True, False]
        done.append(act("complete_annotation_item", "complete", {}))
        item.refresh_from_db()
        got.append((done, scores() - before, item.status))
    assert got[0] == got[1]


@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("seat", [True, False])
async def test_a_viewer_labels_in_a_chat(chat, engine, seat):  # noqa: F811
    state = chat.harness.state
    await sync_to_async(make_viewer)(state)
    chat.engine = engine
    for name in LABELLING:
        chat.registry.register(tool_registry.get(name))
    item, labels = await sync_to_async(queue_item)(state, 1, seat=seat)
    here = {"queue_id": str(item.queue_id), "id": str(item.pk)}
    submit = ("submit_annotation", {**here, "annotations": labels})
    complete = ("complete_annotation_item", here)

    await chat.say(
        "Label this item of my annotation queue as good and complete it",
        calls(submit),
        calls(complete),
    )
    # As for anybody, a change behind a result waits for a yes. Without a seat that yes
    # opens nothing.
    await chat.say("yes", calls(complete), text("That is all."))

    offered = {t["function"]["name"] for t in chat.model.payloads[0]["tools"]}
    assert LABELLING <= offered
    # What is offered beside them still changes nothing.
    assert not offered & {name for name, _ in ORDERS.values()}
    # The note must not make the model refuse what it can do.
    assert "annotator" in ROLE_NOTE
    assert json.dumps(ROLE_NOTE)[1:-1] in sent(chat, 0)
    first, second = await chat.replies()
    expected = "completed" if seat else "error"
    for call in (first.tool_calls[0], second.tool_calls[0]):
        assert call["status"] == expected, call["result_full"]
    if not seat:
        said = first.tool_calls[0]["result_full"]
        assert "Only queue annotators or managers can annotate items." in said
    assert await sync_to_async(scores)() == (1 if seat else 0)
    await item.arefresh_from_db()
    done = QueueItemStatus.COMPLETED if seat else QueueItemStatus.PENDING
    assert item.status == done.value
    # Never the advice to get the Member role: it is not needed for this.
    assert "Member role" not in json.dumps([first.tool_calls, second.tool_calls])


@pytest.mark.asyncio
@BOTH
async def test_a_tool_that_is_only_elsewhere_is_no_matter_of_the_role(chat, engine):  # noqa: F811
    await sync_to_async(make_viewer)(chat.harness.state)
    chat.engine = engine
    away = Tool("submit_annotation", "done", "annotations", annotations=WRITE)
    away.generated = generated("POST", entitlement="not_in_this_plan")
    chat.registry.register(away)
    with patch("ee.falcon_ai.modes.check_ee_feature", side_effect=NotInPlan):
        await chat.say("Label it", calls(("submit_annotation", {})), text("I can't."))
    [reply] = await chat.replies()
    [call] = reply.tool_calls
    assert call["status"] == "error"
    assert ROLE_REFUSAL not in call["result_full"]
    assert away.ran == []


# ── A turn over the socket ────────────────────────────────────────────────────

ORDERS = {
    "change": ("create_dataset", {"item": "refunds"}),
    "deletion": ("delete_dataset", {"item": "refunds"}),
    "paid run": ("evaluate_with_agent", {"item": "refunds"}),
    "access": ("update_user_role", {"item": "ann@example.com"}),
    "connector": ("desk_close_ticket", {"item": "1"}),
}


@pytest.mark.asyncio
@BOTH
@pytest.mark.parametrize("order", list(ORDERS))
async def test_a_viewer_gets_answers_and_no_changes(chat, engine, order):  # noqa: F811
    await sync_to_async(make_viewer)(chat.harness.state)
    chat.engine = engine
    for name in ("evaluate_with_agent", "update_user_role"):
        if chat.registry.get(name) is None:
            chat.registry.register(Tool(name, "done"))
    chat.registry.get("create_dataset").generated = generated("POST")
    chat.registry.get("delete_dataset").generated = generated("DELETE")
    read = ConnectorTool("desk_list_tickets", annotations=READ)
    chat.connectors[:] = [read, ConnectorTool("desk_close_ticket", annotations=WRITE)]
    wanted = ORDERS[order]
    datasets = await Dataset._base_manager.acount()

    await chat.say(
        f"Please do it now: {order} of refunds",
        calls(("list_datasets", {}), wanted),
        text("Your role is read-only."),
    )

    [reply] = await chat.replies()
    assert reply.content == "Your role is read-only."
    first, second = reply.tool_calls
    assert (first["tool_name"], first["status"]) == ("list_datasets", "completed")
    assert (second["tool_name"], second["status"]) == (wanted[0], "error")
    for name, _ in ORDERS.values():
        if (tool := chat.registry.get(name)) is not None:
            assert tool.ran == []
    assert all(tool.ran == [] for tool in chat.connectors)
    assert await Dataset._base_manager.acount() == datasets
    # No question either: a yes could not help.
    row = await Conversation._base_manager.aget(pk=chat.row.pk)
    assert not has_question(row.metadata)
    assert await chat.written() == []
    # The model is told, and is not offered what it may not use.
    request = chat.model.payloads[0]
    offered = {tool["function"]["name"] for tool in request["tools"]}
    assert "list_datasets" in offered
    assert not offered & {name for name, _ in ORDERS.values()}
    assert json.dumps(ROLE_NOTE)[1:-1] in sent(chat, 0)
    if order != "connector":
        assert ROLE_REFUSAL in sent(chat, 1)


@pytest.mark.asyncio
@BOTH
async def test_a_member_is_told_nothing_of_a_role(chat, engine):  # noqa: F811
    chat.engine = engine
    await chat.say(
        "Create a dataset called refunds",
        calls(("create_dataset", {"item": "refunds"})),
        text("Made."),
    )
    assert chat.registry.get("create_dataset").ran
    assert "read-only" not in sent(chat, 0)


@pytest.mark.asyncio
@BOTH
async def test_a_yes_from_before_the_role_was_taken_changes_nothing(chat, engine):  # noqa: F811
    chat.engine = engine
    delete = ("delete_dataset", {"item": "refunds"})
    await chat.say("Delete the refunds dataset", calls(delete))
    row = await Conversation._base_manager.aget(pk=chat.row.pk)
    assert has_question(row.metadata)
    await sync_to_async(make_viewer)(chat.harness.state)
    await chat.say("yes", calls(delete), text("I can't."))
    assert chat.registry.get("delete_dataset").ran == []
