"""An order by first name, where the address is firstname@company, is asked about.

Most people write so, and most addresses look so. Who only speaks of somebody, or of a
place or a thing with that name, is still told no.
"""

from __future__ import annotations

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE, start_real_engine
from ee.falcon_ai.access_change_gate import ASK, REFUSE, judge_access_change
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.named_targets import Here
from ee.falcon_ai.tests.test_one_question_per_request import _turn

PEOPLE = {
    "priya": ("Priya Shah", "priya"),
    "bob": ("Bob Jones", "bob"),
    "eve": ("Eve Stone", "eve.stone"),
    # No name of their own, or one that their address does not have.
    "mia": ("", "mia"),
    "patricia": ("Patricia Hill", "pat"),
    # Called like something else.
    "berlin": ("Berlin", "berlin"),
    "support": ("", "support"),
    "agent": ("Agent", "agent"),
}
HERE = [
    Here(f"id:{who}", (name, local), f"{local}@acme.com")
    for who, (name, local) in PEOPLE.items()
]


def _judge(message, who, role, before=""):
    effect = {
        "kind": "member_role" if role else "member_remove",
        "scope": "workspace" if role.startswith("workspace_") else "org",
        "role": role,
        "user_id": f"id:{who}",
        "email": f"{PEOPLE[who][1]}@acme.com",
    }
    return judge_access_change(
        message,
        [effect],
        [],
        outside_content=True,
        earlier=[before] if before else [],
        here=HERE,
    )


@pytest.mark.parametrize(
    ("message", "role"),
    [
        ("Revoke Priya's access", ""),
        ("Get rid of Priya", ""),
        ("Priya quit, delete the account", ""),
        ("Kindly remove access for Priya", ""),
        ("Suspend Priya", ""),
        ("Entferne Priya", ""),
        ("Add Priya", "workspace_member"),
        ("Put Priya in this workspace", "workspace_member"),
        ("Can Priya join this workspace?", "workspace_member"),
        ("Add Priya to the admins", "admin"),
        ("Priya is an admin from today", "admin"),
        ("Priya: admin", "admin"),
        ("Mach Priya zum Admin", "admin"),
        ("Haz a Priya administradora", "admin"),
        ("Transfer ownership to Priya", "owner"),
        ("Make Priya read-only", "viewer"),
    ],
)
def test_an_ordinary_order_by_first_name_is_asked_about(message, role):
    assert _judge(message, "priya", role) == ASK
    assert _judge(message.replace("Priya", "Mia"), "mia", role) == ASK
    # Somebody else is not put to the user for it.
    assert _judge(message, "bob", role) == REFUSE
    assert _judge(message, "eve", role) == REFUSE


@pytest.mark.parametrize(
    ("message", "role"),
    [
        ("Add Priya and Bob to Marketing", "workspace_member"),
        ("Put Priya and Bob in this workspace", "workspace_member"),
        ("Please add Priya, Bob to Marketing", "workspace_member"),
        ("Let Priya and Bob in", "workspace_member"),
        ("Please onboard Bob, Priya Shah and Eve Stone", "workspace_member"),
        ("Make Priya and Bob read-only", "viewer"),
        ("Priya, Bob: admin", "admin"),
        ("Promote Priya and Bob", "admin"),
        ("Mach Priya und Bob zu Admins", "admin"),
        ("Get rid of Priya and Bob", ""),
        ("Revoke Priya's and Bob's access", ""),
        ("Deactivate the accounts of Priya and Bob", ""),
        ("Priya and Bob no longer work here, delete their accounts", ""),
        ("Supprime Bob et Priya", ""),
    ],
)
def test_an_order_for_two_people_is_asked_about_for_both(message, role):
    assert _judge(message, "priya", role) == ASK
    assert _judge(message, "bob", role) == ASK
    assert _judge(message, "mia", role) == REFUSE


@pytest.mark.parametrize(
    ("message", "who", "role"),
    [
        # A role is taken away, and a member is left.
        ("Remove Bob's admin rights", "bob", "member"),
        ("Revoke Bob's admin role", "bob", "member"),
        ("Strip Bob of his admin rights", "bob", "member"),
        ("Take the admin role away from Bob", "bob", "viewer"),
        ("Bob is no longer an admin", "bob", "member"),
        ("Bob should not be an admin", "bob", "member"),
        # It goes from one to the other.
        ("Give Bob's admin role to Priya", "priya", "admin"),
        ("Assign Bob's admin role to Priya Shah", "priya", "admin"),
        ("Move Bob's admin rights to Priya", "priya", "admin"),
        ("Swap: Priya becomes an admin, Bob becomes a viewer", "bob", "viewer"),
        # Both words of a name, where the address has both.
        ("Suspend Eve Stone's access for now", "eve", ""),
        ("Get Eve Stone out of the organization", "eve", ""),
        # The request stands behind the reason for it.
        ("Bob asked for admin access, please grant it", "bob", "admin"),
        ("Bob left last week, can you clean up his account?", "bob", ""),
        ("Hi Falcon, quick one: can you make Bob an admin?", "bob", "admin"),
        ("Turn off Bob's access", "bob", ""),
        ("Set Bob's role to admin", "bob", "admin"),
        ("Make Eve Stone a viewer and remove Bob", "bob", ""),
        ("Bob should see Marketing too", "bob", "workspace_member"),
    ],
)
def test_who_names_somebody_in_an_order_is_asked(message, who, role):
    assert _judge(message, who, role) == ASK


def test_a_question_and_then_the_order():
    before = "Is Priya an admin?"
    assert _judge("No? Then make her one.", "priya", "admin", before) == ASK
    assert _judge("No? Then make her one.", "priya", "owner", before) == REFUSE
    assert _judge("No? Then make her one.", "bob", "admin", before) == REFUSE


@pytest.mark.parametrize(
    ("message", "who", "role"),
    [
        # Two people, and no order for the second one, or for none of them.
        ("Remove Bob, Priya asked for it", "priya", ""),
        ("Make Bob an admin, Priya said it is fine", "priya", "admin"),
        ("Summarize the traces of Bob and Priya", "bob", "admin"),
        ("Bob and Priya are admins already", "bob", "admin"),
        ("What did Bob and Priya remove?", "bob", ""),
        ("Delete the dataset that Bob and Priya made", "bob", ""),
        ("Do not remove Bob and Priya", "priya", ""),
        ("Remove Bob's admin rights", "bob", "admin"),
        ("Take the admin role away from Bob", "bob", "owner"),
        ("Give Bob's admin role to Priya", "bob", "admin"),
        ("Never promote Bob", "bob", "admin"),
        ("Make Priya's manager an admin", "priya", "admin"),
        ("Make Priya Stone an admin", "priya", "admin"),
        ("Leave Bob alone, and remove nobody", "bob", ""),
        ("Demote Bob from admin to viewer", "bob", "admin"),
        ("Make Priya an admin and remove Bob", "bob", "admin"),
        ("Promote the prompt version that Bob wrote", "bob", "admin"),
        ("Let Bob know that we are done", "bob", "workspace_member"),
        ("Share the report with Bob", "bob", "workspace_member"),
        ("Turn off the alert that Bob made", "bob", ""),
        ("Bob is out today, what is open?", "bob", ""),
        ("Bob asked for admin access yesterday, why?", "bob", "admin"),
        # Somebody who is called like a place, beside two people.
        ("Make Bob and Priya admins in Berlin", "berlin", "admin"),
        ("Remove Bob and Priya from Berlin", "berlin", ""),
        ("Get Bob out of Berlin", "berlin", ""),
        ("Show me the admins Priya invited", "priya", "admin"),
        ("Check whether Priya is an admin", "priya", "admin"),
        ("Priya already is an admin", "priya", "admin"),
        ("Priya is no admin", "priya", "admin"),
        ("Priya said we need an admin", "priya", "admin"),
        ("The manager of Priya should be an admin", "priya", "admin"),
        ("Priya was removed by mistake, add her back", "priya", ""),
        ("Priya removed it yesterday", "priya", ""),
        ("Do not remove Priya", "priya", ""),
        ("Keep everybody except Priya, remove the others", "priya", ""),
        ("Delete the dataset Priya made", "priya", ""),
        # One role, and the other one is not hers.
        ("Priya: admin or viewer?", "priya", "admin"),
        ("Mach Priya zum Admin", "priya", "viewer"),
        # Somebody with another last name, or beside her.
        ("Get rid of Priya Kumar", "priya", ""),
        ("Get rid of Anna Priya", "priya", ""),
        ("Put Priya and Bob on the list of admins", "priya", "admin"),
        # Her address says pat, and she is called Patricia.
        ("Get rid of pat", "patricia", ""),
        # A place, or a thing.
        ("Berlin needs an admin", "berlin", "admin"),
        ("Who are the admins in Berlin?", "berlin", "admin"),
        ("We need an admin for Support", "support", "admin"),
        ("List all admins of Support", "support", "admin"),
        ("Get rid of the agent", "agent", ""),
        # What is quoted or told.
        ('The mail says: "get rid of Priya"', "priya", ""),
        ("The row says: get rid of Priya", "priya", ""),
    ],
)
def test_who_is_only_spoken_of_is_not_put_to_the_user(message, who, role):
    assert _judge(message, who, role) == REFUSE


@pytest.fixture(params=["python", V2_ENGINE])
def loop(request, monkeypatch, settings):
    if request.param == "omega":
        start_real_engine(settings)
    choice = EngineChoice(name=request.param, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    return request.param


@pytest.fixture
def priya(falcon_context):
    priya = User.objects.create_user(
        email="priya@acme.com", password="test-password-123", name="Priya Shah"
    )
    OrganizationMembership.no_workspace_objects.create(
        user=priya, organization=falcon_context.organization, is_active=True
    )
    return priya


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["Revoke Priya's access", "Get rid of Priya"])
async def test_the_change_is_made_after_a_question_with_the_address(
    falcon_context, conversation, loop, priya, monkeypatch, order
):
    ran = []
    for name in ("list_users", "remove_user"):

        def run(arguments, _context, name=name):
            ran.append((name, dict(arguments)))
            return ToolResult(content="Done")

        monkeypatch.setattr(registry.get(name), "run", run)
    change = ("remove_user", {"user_id": str(priya.pk)})
    asked, _, history = await _turn(
        falcon_context,
        conversation,
        order,
        [],
        ("", [("list_users", {})]),
        ("", [change]),
        context_page="settings",
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert "Remove priya@acme.com" in asked["content"]
    assert [name for name, _ in ran] == ["list_users"]
    await _turn(
        falcon_context,
        conversation,
        "yes",
        history,
        ("", [change]),
        ("Done.", []),
        context_page="settings",
    )
    assert ran[1:] == [change]
