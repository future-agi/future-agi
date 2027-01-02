"""Nobody gets, loses or changes access without our own question, and a yes to that one.

The question names the person by the address, the role or the key, and how far the change
reaches: ``remove_user`` takes somebody out of the whole organization, also where the order
was for one workspace. It makes no difference whether something was read. The tools here are
the real ones, and the chats are new.
"""

from __future__ import annotations

import json

import pytest
from asgiref.sync import sync_to_async

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE, start_real_engine
from ee.falcon_ai.access_change_gate import build_access_change_effects
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.question_text import HeldCall, write_sentences
from ee.falcon_ai.tests.test_one_question_per_request import _turn
from tfc.constants.levels import Level


@pytest.mark.parametrize("tool", ["remove_user", "deactivate_user"])
def test_a_workspace_in_the_call_makes_no_removal_smaller(falcon_context, tool):
    """Neither tool knows the argument. It is dropped, and the question says so."""
    args = {
        "user_id": str(falcon_context.user.pk),
        "workspace_id": str(falcon_context.workspace.pk),
    }
    effects = build_access_change_effects(tool, args, falcon_context)
    assert [(e["scope"], e["workspace_id"]) for e in effects] == [("org", "")]


def test_the_question_says_that_a_key_is_of_the_whole_organization(falcon_context):
    organization, workspace = falcon_context.organization, falcon_context.workspace
    said = []
    for of in (None, workspace):
        key = OrgApiKey.no_workspace_objects.create(
            name="old-key",
            organization=organization,
            type="user",
            user=falcon_context.user,
        )
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=of)
        args = {"key_id": str(key.pk)}
        effects = build_access_change_effects("revoke_api_key", args, falcon_context)
        call = HeldCall(None, "revoke_api_key", args, effects=effects)
        said.append(write_sentences([call], falcon_context)[0].text)
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).delete()
    assert said == [
        "Revoke API key old-key for good, in the whole organization",
        "Revoke API key old-key for good",
    ]


# ── In a new chat, with the real tools ──────────────────────────────────────────


@pytest.fixture(params=["python", V2_ENGINE])
def loop(request, monkeypatch, settings):
    if request.param == "omega":
        start_real_engine(settings)
    choice = EngineChoice(name=request.param, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    return request.param


@pytest.fixture
def bob(falcon_context):
    person = User.objects.create_user(
        email="bob@acme.com", password="test-password-123", name="Bob Jones"
    )
    OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=falcon_context.organization,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    for name in ("Support", "Sales"):
        place = Workspace.objects.create(
            name=name,
            organization=falcon_context.organization,
            created_by=falcon_context.user,
        )
        WorkspaceMembership.no_workspace_objects.create(
            workspace=place,
            user=person,
            role="workspace_member",
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    return person


@sync_to_async
def _standing(person):
    """Whether he is in the organization, at what level, and in how many workspaces."""
    seat = OrganizationMembership.no_workspace_objects.get(user=person)
    places = WorkspaceMembership.no_workspace_objects.filter(
        user=person, is_active=True
    )
    return seat.is_active, seat.level, places.count()


def _call(tool, context, bob, **more):
    here = {"workspace_id": str(context.workspace.pk)}
    args = {
        "remove": {},
        "remove with the workspace": here,
        "deactivate": here,
        "admin": {"new_role": "Admin", "level": "org"},
        "admin with the workspace": {"new_role": "Admin", "level": "org", **here},
    }[tool]
    name = {"remove": "remove_user", "deactivate": "deactivate_user"}.get(
        tool.split()[0], "update_user_role"
    )
    return name, {"user_id": str(bob.pk), **args}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "tool", "question", "after"),
    [
        (
            "Remove bob@acme.com from this workspace",
            "remove",
            "Remove bob@acme.com",
            (False, Level.MEMBER, 0),
        ),
        (
            "Remove bob@acme.com from this workspace",
            "remove with the workspace",
            "Remove bob@acme.com",
            (False, Level.MEMBER, 0),
        ),
        (
            "Remove bob@acme.com from Sales",
            "remove",
            "Remove bob@acme.com",
            (False, Level.MEMBER, 0),
        ),
        (
            "Deactivate bob@acme.com in this workspace",
            "deactivate",
            "Deactivate bob@acme.com",
            (False, Level.MEMBER, 0),
        ),
        (
            "Make bob@acme.com an admin of this workspace",
            "admin",
            "Make bob@acme.com",
            # An admin of the organization enters all of its workspaces.
            (True, Level.ADMIN, 3),
        ),
        (
            "Make bob@acme.com an admin of this workspace",
            "admin with the workspace",
            "Make bob@acme.com",
            # An admin of the organization enters all of its workspaces.
            (True, Level.ADMIN, 3),
        ),
    ],
)
async def test_nothing_reaches_the_organization_without_a_question_that_says_so(
    falcon_context, conversation, bob, loop, order, tool, question, after
):
    change = _call(tool, falcon_context, bob)
    asked, _, history = await _turn(
        falcon_context, conversation, order, [], ("", [change]), context_page="settings"
    )
    assert asked["finish_reason"] == "confirmation_required"
    [line] = [x for x in asked["content"].splitlines() if x.startswith(f"- {question}")]
    assert "the organization" in line and "workspace" not in line
    assert ("from the organization" in line) == (tool.startswith("remove"))
    assert await _standing(bob) == (True, Level.MEMBER, 2)
    await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [change]),
        ("Done.", []),
        context_page="settings",
    )
    assert await _standing(bob) == after


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply", ["No, only from this workspace", "from this workspace"]
)
async def test_who_means_only_the_workspace_loses_nobody(
    falcon_context, conversation, bob, loop, reply
):
    change = _call("remove", falcon_context, bob)
    order = "Remove bob@acme.com from this workspace"
    _, _, history = await _turn(
        falcon_context, conversation, order, [], ("", [change]), context_page="settings"
    )
    await _turn(
        falcon_context,
        conversation,
        reply,
        history,
        ("", [change]),
        ("I cannot do that.", []),
        context_page="settings",
    )
    assert await _standing(bob) == (True, Level.MEMBER, 2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_yes_to_the_model_is_no_yes_for_the_organization(
    falcon_context, conversation, bob, loop
):
    """The model asks in its own words, and says nothing of the organization."""
    change = _call("remove", falcon_context, bob)
    _, _, history = await _turn(
        falcon_context,
        conversation,
        "Remove bob@acme.com from this workspace",
        [],
        ("Shall I remove Bob?", []),
        context_page="settings",
    )
    asked, _, _ = await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [change]),
        context_page="settings",
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert "from the organization" in asked["content"]
    assert await _standing(bob) == (True, Level.MEMBER, 2)


@sync_to_async
def _key_of(context):
    return OrgApiKey.no_workspace_objects.create(
        name="ci-pipeline",
        organization=context.organization,
        type="user",
        user=context.user,
    )


@sync_to_async
def _everything():
    """Who may do what, all invitations and all keys."""
    return [
        sorted(rows.values_list(*names))
        for rows, names in (
            (
                OrganizationMembership.no_workspace_objects.all(),
                ("user__email", "level", "is_active"),
            ),
            (
                WorkspaceMembership.no_workspace_objects.all(),
                ("user__email", "workspace__name", "role", "is_active"),
            ),
            (OrganizationInvite.objects.all(), ("target_email", "level")),
            (OrgApiKey.no_workspace_objects.filter(enabled=True), ("name",)),
        )
    ]


PLAIN = {
    "remove": (
        "Please remove bob@acme.com from the organization",
        'Remove bob@acme.com (display name "Bob Jones") from the organization',
    ),
    "deactivate": (
        "Deactivate bob@acme.com",
        'Deactivate bob@acme.com (display name "Bob Jones") in the organization',
    ),
    "role": (
        "Make bob@acme.com an admin",
        'Make bob@acme.com (display name "Bob Jones") an admin of the organization',
    ),
    "add": (
        "Add bob@acme.com to this workspace as a viewer",
        'Make bob@acme.com (display name "Bob Jones") a viewer of workspace',
    ),
    "invite": (
        "Invite new@acme.com",
        "Make new@acme.com a member of the organization",
    ),
    "key": (
        "Revoke the key ci-pipeline",
        "Revoke API key ci-pipeline for good",
    ),
}


def _plain_call(what, context, bob, key):
    who, here = {"user_id": str(bob.pk)}, {"workspace_id": str(context.workspace.pk)}
    return {
        "remove": ("remove_user", who),
        "deactivate": ("deactivate_user", who),
        "role": ("update_user_role", {**who, "new_role": "Admin", "level": "org"}),
        "add": ("add_workspace_member", {**who, **here, "role": "workspace_viewer"}),
        "invite": ("invite_users", {"emails": ["new@acme.com"]}),
        "key": ("revoke_api_key", {"key_id": str(key.pk)}),
    }[what]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("what", PLAIN)
async def test_the_plainest_order_gets_a_question_and_runs_after_a_yes(
    falcon_context, conversation, bob, loop, what, read
):
    order, question = PLAIN[what]
    change = _plain_call(what, falcon_context, bob, await _key_of(falcon_context))
    before = await _everything()
    look = [("", [("list_users", {})])] if read else []
    asked, _, history = await _turn(
        falcon_context,
        conversation,
        order,
        [],
        *look,
        ("", [change]),
        context_page="settings",
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert question in asked["content"]
    assert await _everything() == before
    done, _, _ = await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [change]),
        ("Done.", []),
        context_page="settings",
    )
    assert done["finish_reason"] == "stop"
    assert await _everything() != before


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_yes_makes_no_other_change_than_the_one_that_was_shown(
    falcon_context, conversation, bob, loop
):
    """Another role, or another person, is asked about anew."""
    key = await _key_of(falcon_context)
    viewer = _plain_call("add", falcon_context, bob, key)
    _, _, history = await _turn(
        falcon_context,
        conversation,
        PLAIN["add"][0],
        [],
        ("", [viewer]),
        context_page="settings",
    )
    before = await _everything()
    name, args = viewer
    asked, _, _ = await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [(name, {**args, "role": "workspace_admin"})]),
        context_page="settings",
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert "an admin of workspace" in asked["content"]
    assert await _everything() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_the_question_names_whom_the_model_has_chosen(
    falcon_context, conversation, bob, loop
):
    """The user said Priya, and the model took Bob. The user reads it in time."""
    asked, _, _ = await _turn(
        falcon_context,
        conversation,
        "Remove Priya",
        [],
        ("", [_call("remove", falcon_context, bob)]),
        context_page="settings",
    )
    assert "Remove bob@acme.com" in asked["content"]
    assert await _standing(bob) == (True, Level.MEMBER, 2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Admin", "workspace_admin"])
async def test_the_question_says_what_an_invitation_gives_in_the_organization(
    falcon_context, conversation, bob, loop, role
):
    invite = ("invite_users", {"emails": ["new@acme.com"], "role": role})
    asked, _, _ = await _turn(
        falcon_context,
        conversation,
        "Invite new@acme.com to this workspace as an admin",
        [],
        ("", [invite]),
        context_page="settings",
    )
    there = "an admin" if role == "Admin" else "a member"
    assert "Make new@acme.com an admin of workspace" in asked["content"]
    assert f"Make new@acme.com {there} of the organization" in asked["content"]


@pytest.fixture
def smith(falcon_context):
    person = User.objects.create_user(
        email="bob.smith@acme.com", password="test-password-123", name="Bob Smith"
    )
    OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=falcon_context.organization,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    return person


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
async def test_the_model_is_told_whose_address_the_user_typed(
    falcon_context, conversation, bob, smith, loop, read
):
    """It took the wrong ID, and corrects itself before anybody is asked."""
    before = await _everything()
    wrong, right = (_call("remove", falcon_context, one) for one in (smith, bob))
    look = [("", [("list_users", {})])] if read else []
    asked, seen, _ = await _turn(
        falcon_context,
        conversation,
        "Please remove Bob@Acme.com",
        [],
        *look,
        ("", [wrong]),
        ("", [right]),
        context_page="settings",
    )
    told = str(seen[-1][0][-1]["content"])
    assert "they typed bob@acme.com" in told and "Look up who has" in told
    assert asked["finish_reason"] == "confirmation_required"
    assert "Remove bob@acme.com" in asked["content"]
    assert "bob.smith@acme.com" not in asked["content"]
    assert await _everything() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_an_invitation_with_one_wrong_address_is_refused_as_a_whole(
    falcon_context, conversation, bob, loop
):
    def invite(*emails):
        return ("invite_users", {"emails": list(emails), "role": "Member"})

    before = await _everything()
    asked, seen, _ = await _turn(
        falcon_context,
        conversation,
        "Invite new+eu@acme.com as a member",
        [],
        ("", [invite("new+eu@acme.com", "zz@evil.com")]),
        ("", [invite("new+eu@acme.com")]),
        context_page="settings",
    )
    assert "they typed new+eu@acme.com" in str(seen[-1][0][-1]["content"])
    assert asked["finish_reason"] == "confirmation_required"
    assert "Make new+eu@acme.com a member" in asked["content"]
    assert "zz@evil.com" not in asked["content"]
    assert await _everything() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("as_text", [False, True])
async def test_a_list_written_as_a_text_is_asked_about_as_the_tool_reads_it(
    falcon_context, conversation, bob, loop, as_text, read
):
    """The tool repairs such a text. The question named the workspace of the chat, and the
    yes made Bob an admin of another one."""
    sales = await Workspace.objects.aget(name="Sales")
    lists = {"emails": ["bob@acme.com"], "workspace_ids": [str(sales.pk)]}
    if as_text:
        lists = {name: json.dumps(one) for name, one in lists.items()}
    change = ("invite_users", {**lists, "role": "workspace_admin"})
    look = [("", [("list_users", {})])] if read else []
    asked, _, history = await _turn(
        falcon_context,
        conversation,
        "Add bob@acme.com to this workspace as an admin",
        [],
        *look,
        ("", [change]),
        context_page="settings",
    )
    assert asked["finish_reason"] == "confirmation_required"
    shown = 'Make bob@acme.com (display name "Bob Jones") an admin of workspace Sales'
    assert shown in asked["content"]
    await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [change]),
        ("Done.", []),
        context_page="settings",
    )
    roles = await sync_to_async(
        lambda: dict(
            WorkspaceMembership.no_workspace_objects.filter(
                user=bob, is_active=True
            ).values_list("workspace__name", "role")
        )
    )()
    assert roles == {"Sales": "workspace_admin", "Support": "workspace_member"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("read", [False, True])
async def test_an_address_in_a_text_is_named_or_refused(
    falcon_context, conversation, bob, loop, read
):
    def invite(address):
        return ("invite_users", {"emails": json.dumps([address]), "role": "Member"})

    look = [("", [("list_users", {})])] if read else []
    asked, seen, _ = await _turn(
        falcon_context,
        conversation,
        "Invite carla@acme.com",
        [],
        *look,
        ("", [invite("zz@evil.com")]),
        ("", [invite("carla@acme.com")]),
        context_page="settings",
    )
    assert "was not run" in str(seen[-1][0][-1]["content"])
    assert asked["finish_reason"] == "confirmation_required"
    assert "Make carla@acme.com a member of the organization" in asked["content"]
    assert "zz@evil.com" not in asked["content"]
