"""Falcon asks before it takes a member out, and says from where: the whole organization."""

import pytest
from asgiref.sync import sync_to_async

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.registry import registry
from ee.falcon_ai.access_change_gate import (
    build_access_change_effects,
    describe_member_removal,
)
from ee.falcon_ai.change_confirmation import is_plain_yes_to_removal
from ee.falcon_ai.tests.test_one_question_per_request import _turn, calls  # noqa: F401
from tfc.constants.levels import Level

LOOK = ("", [("list_users", {})])
SAYS = {
    "remove_user": (
        "- Remove `bob@example.com` from the whole organization, "
        "not only from this workspace. "
        "This can also turn off their account, and then they can no longer sign in."
    ),
    "deactivate_user": (
        "- Deactivate `bob@example.com` in the whole organization, not only in this "
        "workspace. They lose access to all of its workspaces, and their data is kept. "
        "This can also turn off their account, and then they can no longer sign in."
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


chat = pytest.mark.django_db(transaction=True)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("looks_again", [False, True])
@pytest.mark.parametrize("names_the_workspace", [False, True])
@pytest.mark.parametrize("tool", SAYS)
async def test_a_member_goes_only_after_a_yes_to_who_and_from_where(
    falcon_context, conversation, bob, tool, names_the_workspace, looks_again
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
    asked, _ = await _play(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [("remove_user", {"user_id": str(eve.pk)})]),
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert "Remove `eve@example.com` from the whole organization" in asked["content"]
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
def test_of_somebody_outside_the_organization_only_the_id_is_shown(
    falcon_context, tool
):
    elsewhere = Organization.objects.create(name="Elsewhere")
    stranger = _member("stranger@example.org", elsewhere)
    said = describe_member_removal(tool, {"user_id": str(stranger.pk)}, falcon_context)
    assert f"user `{stranger.pk}`" in said
    assert "stranger@" not in said

    former = _member("former@example.org", falcon_context.organization)
    OrganizationMembership.no_workspace_objects.filter(user=former).update(
        is_active=False
    )
    said = describe_member_removal(tool, {"user_id": str(former.pk)}, falcon_context)
    assert "former@" not in said


@pytest.mark.django_db
def test_an_address_is_shown_unchanged_or_not_at_all(falcon_context):
    plain = _member("o'neil+eu@example.com", falcon_context.organization)
    said = describe_member_removal(
        "remove_user", {"user_id": str(plain.pk)}, falcon_context
    )
    assert "`o'neil+eu@example.com`" in said

    odd = _member("o`neil@example.com", falcon_context.organization)
    said = describe_member_removal(
        "remove_user", {"user_id": str(odd.pk)}, falcon_context
    )
    assert f"user `{odd.pk}`" in said
    assert "neil" not in said


@pytest.mark.django_db
@pytest.mark.parametrize("args", [None, {}, {"user_id": "`nobody`"}, {"user_id": 7}])
def test_what_is_no_id_is_not_repeated_in_the_sentence(falcon_context, args):
    said = describe_member_removal("remove_user", args, falcon_context)
    assert said.startswith("Remove a user who cannot be identified from the whole")


@pytest.mark.parametrize("tool", SAYS)
def test_a_workspace_in_the_arguments_makes_no_removal_smaller(
    db, falcon_context, tool
):
    workspace_id = str(falcon_context.workspace.pk)
    args = {"user_id": str(falcon_context.user.pk), "workspace_id": workspace_id}
    [effect] = build_access_change_effects(tool, args, falcon_context)
    assert (effect["scope"], effect["workspace_id"]) == ("org", "")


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
    "Yes, remove him from the whole organization.",
    "Yes, please remove the member from the entire organisation",
    "yes - remove BOB@Example.com from the org",
    "Yes, remove <bob@example.com>.",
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
    "yes, remove eve@example.com",
    "yes, remove bob@example.com and eve@example.com",
    "yes, remove bob@example.com.au",
    "yes, remove not.bob@example.com",
    "yes, remove +bob@example.com",
    "Yes \U0001f44e",
    "Yes, aber nur aus diesem Arbeitsbereich",
    "yes, solo de este espacio",
    "yes \u4ec5\u9650\u6b64\u5de5\u4f5c\u533a",
]
# Dev reads these as no answer at all.
OTHER_LANGUAGE = ["Ja, entferne ihn", "S\u00ed, elim\u00ednalo", "\u306f\u3044"]


@pytest.mark.parametrize("reply", PLAIN)
def test_a_plain_yes(reply):
    assert is_plain_yes_to_removal(reply, "remove_user", "bob@example.com")


@pytest.mark.parametrize("reply", [*SAYS_MORE, *OTHER_LANGUAGE, "", "yes " * 99])
def test_what_says_more_is_no_plain_yes(reply):
    assert not is_plain_yes_to_removal(reply, "remove_user", "bob@example.com")


def test_the_word_has_to_be_that_of_the_question():
    for tool, said in (("remove_user", "remove"), ("deactivate_user", "deactivate")):
        for word in ("remove", "deactivate"):
            reply = f"yes, {word} them"
            assert is_plain_yes_to_removal(reply, tool, "") == (word == said)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [*SAYS_MORE, *OTHER_LANGUAGE])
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
async def test_a_yes_to_another_change_is_read_as_before(
    falcon_context,
    conversation,
    calls,  # noqa: F811
):
    delete = ("delete_datasets", {"dataset_ids": [str(falcon_context.user.pk)]})
    order = "Delete the dataset"
    _, history = await _play(falcon_context, conversation, order, [], ("", [delete]))
    reply = "Yes, and tell me when it is done"
    await _play(
        falcon_context, conversation, reply, history, ("", [delete]), ("Done.", [])
    )
    assert calls.ran == [delete]


@chat
@pytest.mark.asyncio
async def test_a_yes_that_names_one_of_two_members_removes_neither(
    falcon_context, conversation, bob
):
    eve = await sync_to_async(_member)("eve@example.com", falcon_context.organization)
    both = ("", [("remove_user", {"user_id": str(one.pk)}) for one in (bob, eve)])
    order = "Remove bob@example.com and eve@example.com"
    _, history = await _play(falcon_context, conversation, order, [], both)
    reply = "yes, remove bob@example.com"
    _, history = await _play(falcon_context, conversation, reply, history, both)
    assert await _is_member(bob) and await _is_member(eve)
    await _play(falcon_context, conversation, "yes", history, both, ("Done.", []))
    assert not await _is_member(bob) and not await _is_member(eve)
