"""Falcon asks before it takes a member out, says from where, and takes only a plain yes."""

import pytest
from asgiref.sync import sync_to_async
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.registry import registry
from ai_tools.tools.users import _membership
from ee.falcon_ai.access_change_gate import build_access_change_effects
from ee.falcon_ai.question_text import SIGN_IN, HeldCall, write_sentences
from ee.falcon_ai.tests.test_access_change_reach import loop  # noqa: F401
from ee.falcon_ai.tests.test_one_question_per_request import _turn, calls  # noqa: F401
from tfc.constants.levels import Level

LOOK = ("", [("list_users", {})])
SAYS = {
    "remove_user": (
        "- Remove bob@example.com from the organization. This can also turn off their "
        "account, and then they can no longer sign in\n"
    ),
    "deactivate_user": (
        "- Deactivate bob@example.com in the organization. This can also turn off their "
        "account, and then they can no longer sign in\n"
    ),
}


def _member(email, organization, workspace=None):
    person = User.objects.create_user(
        email=email, password="test-password-123", name="Bob"
    )
    OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=person,
            role="workspace_member",
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    return person


@pytest.fixture
def bob(falcon_context):
    return _member(
        "bob@example.com", falcon_context.organization, falcon_context.workspace
    )


@sync_to_async
def _is_member(person):
    return OrganizationMembership.no_workspace_objects.get(user=person).is_active


async def _play(context, conversation, message, history, *script, **options):
    options = {"context_page": "settings", **options}
    reply, _, history = await _turn(
        context, conversation, message, history, *script, **options
    )
    return reply, history


def _question(tool, args, context):
    effects = build_access_change_effects(tool, args, context)
    call = HeldCall(None, tool, args, effects=effects)
    return write_sentences([call], context)[0].text


chat = pytest.mark.django_db(transaction=True)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("looks_again", [False, True])
@pytest.mark.parametrize("names_the_workspace", [False, True])
@pytest.mark.parametrize("tool", SAYS)
async def test_a_member_goes_only_after_a_yes_to_who_and_from_where(
    falcon_context,
    conversation,
    bob,
    loop,  # noqa: F811
    tool,
    names_the_workspace,
    looks_again,
):
    args = {"user_id": str(bob.pk)}
    if names_the_workspace:
        args["workspace_id"] = str(falcon_context.workspace.pk)
    change = ("", [(tool, args)])
    asked, history = await _play(
        falcon_context,
        conversation,
        "Remove bob@example.com from this workspace",
        [],
        change,
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert SAYS[tool] in asked["content"]
    assert await _is_member(bob)

    look = [LOOK] if looks_again else []
    done, _ = await _play(
        falcon_context, conversation, "yes", history, *look, change, ("Done.", [])
    )
    assert done["finish_reason"] == "stop"
    assert done["tool_calls"][-1]["status"] == "completed"
    assert not await _is_member(bob)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["cancel", "no", "what does that change?"])
async def test_without_a_yes_the_member_stays(falcon_context, conversation, bob, reply):
    change = ("", [("remove_user", {"user_id": str(bob.pk)})])
    order = "Remove bob@example.com"
    _, history = await _play(falcon_context, conversation, order, [], change)
    await _play(falcon_context, conversation, reply, history, change, ("Ok.", []))
    assert await _is_member(bob)


@chat
@pytest.mark.asyncio
async def test_a_yes_to_one_member_removes_no_other(falcon_context, conversation, bob):
    eve = await sync_to_async(_member)("eve@example.com", falcon_context.organization)
    order = "Remove bob@example.com"
    _, history = await _play(
        falcon_context,
        conversation,
        order,
        [],
        ("", [("remove_user", {"user_id": str(bob.pk)})]),
    )
    reply, _ = await _play(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [("remove_user", {"user_id": str(eve.pk)})]),
        ("I did not do that.", []),
    )
    assert "was not run" in reply["tool_calls"][-1]["result_full"]
    assert await _is_member(bob) and await _is_member(eve)


@chat
@pytest.mark.asyncio
async def test_after_something_was_read_the_change_is_refused_and_not_asked_about(
    falcon_context, conversation, bob
):
    change = ("", [("remove_user", {"user_id": str(bob.pk)})])
    reply, _ = await _play(
        falcon_context, conversation, "Who is here?", [], LOOK, change, ("No.", [])
    )
    assert reply["finish_reason"] == "stop"
    assert "was not run" in reply["tool_calls"][-1]["result_full"]
    assert "Confirmation required" not in reply["content"]
    assert await _is_member(bob)


@pytest.mark.django_db
@pytest.mark.parametrize("tool", SAYS)
def test_of_somebody_outside_the_organization_no_address_is_shown(falcon_context, tool):
    elsewhere = Organization.objects.create(name="Elsewhere")
    stranger = _member("stranger@example.org", elsewhere)
    former = _member("former@example.org", falcon_context.organization)
    OrganizationMembership.no_workspace_objects.filter(user=former).update(
        is_active=False
    )
    for person in (stranger, former):
        said = _question(tool, {"user_id": str(person.pk)}, falcon_context)
        assert "a person (name not found)" in said
        assert "@" not in said


@pytest.mark.django_db
@pytest.mark.parametrize("args", [{}, {"user_id": "`nobody`"}, {"user_id": 7}])
def test_what_is_no_id_is_not_repeated_in_the_sentence(falcon_context, args):
    said = _question("remove_user", args, falcon_context)
    assert said == "Remove a person (name not found) from the organization"


# ── Whether they can still sign in ──────────────────────────────────────────────


def _only_here(person, elsewhere):
    pass


def _also_elsewhere(person, elsewhere):
    OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=elsewhere,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )


def _no_longer_elsewhere(person, elsewhere):
    _also_elsewhere(person, elsewhere)
    OrganizationMembership.no_workspace_objects.filter(
        user=person, organization=elsewhere
    ).update(is_active=False)


def _linked_elsewhere(person, elsewhere):
    """An older account, from before there were memberships."""
    User.objects.filter(pk=person.pk).update(organization=elsewhere)


def _turned_off_before(person, elsewhere):
    User.objects.filter(pk=person.pk).update(is_active=False)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("tool", SAYS)
@pytest.mark.parametrize(
    ("standing", "warned"),
    [
        (_only_here, {"remove_user", "deactivate_user"}),
        (_also_elsewhere, set()),
        (_no_longer_elsewhere, {"remove_user", "deactivate_user"}),
        # Of the two tools only the first counts such a link.
        (_linked_elsewhere, {"deactivate_user"}),
        (_turned_off_before, set()),
    ],
)
def test_the_question_warns_exactly_where_the_tool_turns_the_account_off(
    falcon_context, bob, tool, standing, warned
):
    standing(bob, Organization.objects.create(name="Elsewhere"))
    args = {"user_id": str(bob.pk)}
    said = _question(tool, args, falcon_context)
    assert (SIGN_IN in said) == (tool in warned)

    bob.refresh_from_db()
    before = bob.is_active
    result = registry.get(tool).run(args, falcon_context)
    bob.refresh_from_db()
    assert result.is_error == (tool == "deactivate_user" and not before)
    assert (before and not bob.is_active) == (tool in warned)


@pytest.mark.django_db
def test_where_nobody_could_look_the_question_warns(falcon_context, bob, monkeypatch):
    def broken(*_args):
        raise DatabaseError("gone")

    monkeypatch.setattr(_membership, "ids_in_another_organization", broken)
    said = _question("remove_user", {"user_id": str(bob.pk)}, falcon_context)
    assert said.endswith(SIGN_IN)


@pytest.mark.django_db
@pytest.mark.parametrize("tool", SAYS)
def test_without_an_organization_there_is_a_question_all_the_same(bob, tool):
    """The tool refuses such a call itself."""
    said = _question(tool, {"user_id": str(bob.pk)}, None)
    assert "the organization" in said and SIGN_IN not in said


@pytest.mark.django_db
def test_many_removals_ask_the_database_as_often_as_one(falcon_context):
    organization = falcon_context.organization
    people = [_member(f"person-{n}@example.com", organization) for n in range(10)]
    held = []
    for person in people:
        args = {"user_id": str(person.pk)}
        effects = build_access_change_effects("remove_user", args, falcon_context)
        held.append(HeldCall(None, "remove_user", args, effects=effects))
    asked = []
    for calls_held in (held[:1], held):
        with CaptureQueriesContext(connection) as queries:
            said = write_sentences(calls_held, falcon_context)
        assert all(SIGN_IN in one.text for one in said)
        asked.append(len(queries))
    assert asked[0] == asked[1]


# ── Only a plain yes ────────────────────────────────────────────────────────────

PLAIN = [
    "yes",
    "YES!",
    "ok do it",
    "Ok, do it.",
    "confirm",
    "I confirm this",
    "Confirmed, thanks",
    "go ahead, please",
    "Yes \U0001f44d\U0001f3fd",
    "S\u00ed, elim\u00ednalo",
    "\u306f\u3044",
]
SAYS_MORE = [
    "Yes, but only from this workspace",
    "YES, ONLY FROM THIS WORKSPACE!",
    "yes, tomorrow",
    "yes, and Anna too",
    "yes, not the organization",
    "yes, remove me",
    "yes for now",
    "yes, deactivate him",
    "yes, remove bob@example.com and eve@example.com",
    "Yes \U0001f44e",
    "Yes, aber nur aus diesem Arbeitsbereich",
    "yes, solo de este espacio",
    "yes \u4ec5\u9650\u6b64\u5de5\u4f5c\u533a",
]
# Agreement too, in words the question does not use: one more question is no harm.
NOT_SURE = [
    "Yes, remove him from the whole organization.",
    "yes - remove BOB@Example.com from the org",
    "Yes, remove <bob@example.com>.",
    "Ja, entferne ihn",
]
SOMEBODY_ELSE = [
    "yes, remove eve@example.com",
    "yes, remove bob@example.com.au",
    "yes, remove not.bob@example.com",
    "yes, remove +bob@example.com",
]


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [*SAYS_MORE, *NOT_SURE])
async def test_a_reply_that_says_more_is_asked_about_again(
    falcon_context, conversation, bob, reply
):
    change = ("", [("remove_user", {"user_id": str(bob.pk)})])
    order = "Remove bob@example.com from this workspace"
    _, history = await _play(falcon_context, conversation, order, [], change)
    again, history = await _play(falcon_context, conversation, reply, history, change)
    assert again["finish_reason"] == "confirmation_required"
    assert SAYS["remove_user"] in again["content"]
    assert await _is_member(bob)
    await _play(falcon_context, conversation, "yes", history, change, ("Done.", []))
    assert not await _is_member(bob)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("reply", SOMEBODY_ELSE)
async def test_a_yes_that_names_somebody_else_removes_nobody(
    falcon_context, conversation, bob, reply
):
    change = ("", [("remove_user", {"user_id": str(bob.pk)})])
    order = "Remove bob@example.com"
    _, history = await _play(falcon_context, conversation, order, [], change)
    await _play(falcon_context, conversation, reply, history, change, ("Ok.", []))
    assert await _is_member(bob)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("reply", PLAIN)
async def test_a_plain_yes_removes_the_member(falcon_context, conversation, bob, reply):
    change = ("", [("remove_user", {"user_id": str(bob.pk)})])
    order = "Remove bob@example.com"
    _, history = await _play(falcon_context, conversation, order, [], change)
    await _play(falcon_context, conversation, reply, history, change, ("Done.", []))
    assert not await _is_member(bob)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("plain", [True, False])
async def test_one_reply_to_a_removal_and_something_else(
    falcon_context,
    conversation,
    bob,
    calls,  # noqa: F811
    plain,
):
    delete = ("delete_datasets", {"dataset_ids": [str(bob.pk)]})
    both = ("", [("remove_user", {"user_id": str(bob.pk)}), delete])
    # No page offers both.
    tools = [registry.get(name) for name in ("remove_user", "delete_datasets")]
    order = "Remove bob@example.com and delete the dataset"
    asked, history = await _play(
        falcon_context, conversation, order, [], both, tools_override=tools
    )
    assert "`remove_user` with" in asked["content"]
    assert "`delete_datasets` with" in asked["content"]
    reply = "yes" if plain else "Yes, but keep the dataset"
    await _play(
        falcon_context,
        conversation,
        reply,
        history,
        both,
        ("Done.", []),
        tools_override=tools,
    )
    assert await _is_member(bob) != plain
    assert calls.ran == ([delete] if plain else [])


@chat
@pytest.mark.asyncio
async def test_a_yes_that_names_one_of_two_members_asks_about_that_one(
    falcon_context, conversation, bob
):
    eve = await sync_to_async(_member)("eve@example.com", falcon_context.organization)
    both = ("", [("remove_user", {"user_id": str(one.pk)}) for one in (bob, eve)])
    order = "Remove bob@example.com and eve@example.com"
    _, history = await _play(falcon_context, conversation, order, [], both)
    reply = "yes, remove bob@example.com"
    asked, history = await _play(falcon_context, conversation, reply, history, both)
    assert asked["finish_reason"] == "confirmation_required"
    assert "eve@example.com" not in asked["content"]
    assert await _is_member(bob) and await _is_member(eve)
    await _play(falcon_context, conversation, "yes", history, both, ("Done.", []))
    assert not await _is_member(bob) and await _is_member(eve)
