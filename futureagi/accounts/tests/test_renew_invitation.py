"""Renewing an invitation from the members page of an own (self-hosted) server.

The bodies are the ones the page sends. ``invitation-resend-grants.test.jsx`` in
the frontend compares what the form sends with the same file, so the page and
this address cannot drift apart unnoticed.
"""

import json
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.invite_tokens import invite_token_generator
from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invite_identity import resolve_invite_account
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

INVITE_URL = "/accounts/organization/invite/"
RESEND_URL = "/accounts/organization/invite/resend/"
OLDER_RESEND_URL = "/accounts/user/resend-invite/"
MEMBERS_URL = "/accounts/organization/members/"
BODIES = Path(__file__).parent / "fixtures" / "renew_invitation_bodies.json"
PAGE_INVITE = "00000000-0000-4000-8000-000000000001"
PAGE_WORKSPACE_A = "00000000-0000-4000-8000-00000000000a"
PAGE_WORKSPACE_B = "00000000-0000-4000-8000-00000000000b"
EMAIL = "invited@renew.example.com"
PASSWORD = "Renewed-pass-2026!"
CANCEL_URL = "/accounts/organization/invite/cancel/"
RENEWED = (
    "Invitation renewed. Copy the new link from the members list. No email was sent."
)
SEND_THE_EMAIL = (
    "Invitation renewed, but there is no link to copy for this person. Send them "
    "the email."
)
INVITE_AGAIN = (
    "Invitation renewed, but there is no link to copy for this person. Cancel the "
    "invitation and invite them again."
)
ONLY_BY_EMAIL = (
    "Invitation renewed, but this person can join only by email, and this server "
    "does not send email. Set up email, then renew the invitation."
)
MAIL = override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend")
NO_MAIL = override_settings(
    EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend"
)


@pytest.fixture
def sent():
    """The addresses the server mailed."""
    addresses = []
    with patch(
        "accounts.utils.email_helper",
        side_effect=lambda _subject, _template, _context, to: addresses.extend(to),
    ):
        yield addresses


@pytest.fixture
def own_server():
    with patch("tfc.ee_gating.is_oss", return_value=True):
        yield


@pytest.fixture
def workspace_b(organization, user):
    return Workspace.objects.create(
        name="Renew B", organization=organization, is_active=True, created_by=user
    )


@pytest.fixture
def invite(auth_client, organization, workspace, workspace_b, sent, commit_callbacks):
    """An invitation as the page makes it: A as Workspace Admin, B as Viewer."""
    with commit_callbacks():
        answer = auth_client.post(
            INVITE_URL,
            {
                "emails": [EMAIL],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_ADMIN,
                    },
                    {
                        "workspace_id": str(workspace_b.id),
                        "level": Level.WORKSPACE_VIEWER,
                    },
                ],
            },
            format="json",
        )
    assert answer.status_code == status.HTTP_200_OK, answer.json()
    sent.clear()
    return OrganizationInvite.objects.get(target_email=EMAIL)


@pytest.fixture
def commit_callbacks(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


def _page_body(name, invite, workspace, workspace_b):
    text = json.dumps(json.loads(BODIES.read_text())[name])
    for placeholder, real in (
        (PAGE_INVITE, invite.id),
        (PAGE_WORKSPACE_A, workspace.id),
        (PAGE_WORKSPACE_B, workspace_b.id),
    ):
        text = text.replace(placeholder, str(real))
    return json.loads(text)


def _listed_link(client):
    rows = client.get(MEMBERS_URL).json()["result"]["results"]
    return next(row["invite_link"] for row in rows if row["email"] == EMAIL)


def _renew(client, invite):
    answer = client.post(
        RESEND_URL,
        {"invite_id": str(invite.id), "send_email": False},
        format="json",
    )
    assert answer.status_code == status.HTTP_200_OK, answer.json()
    return answer.json()["result"]


def _invited_again(client, invite, workspace):
    """The links that come with a new invitation in place of this one."""
    client.delete(CANCEL_URL, {"invite_id": str(invite.id)}, format="json")
    answer = client.post(
        INVITE_URL,
        {
            "emails": [EMAIL],
            "org_level": Level.VIEWER,
            "workspace_access": [{"workspace_id": str(workspace.id)}],
        },
        format="json",
    )
    assert answer.json()["result"]["invited"] == [EMAIL], answer.json()
    return [one["invite_link"] for one in answer.json()["result"].get("invites", [])]


def _open(link):
    return APIClient().get(_accept_url(link))


def _accept_url(link):
    uid, token = urlsplit(link).path.rstrip("/").rsplit("/", 2)[1:]
    return f"/accounts/accept-invitation/{uid}/{token}/"


def _client(organization, workspace, email, role, level, workspace_level=None):
    person = User.objects.create_user(
        email=email,
        password=PASSWORD,
        name=role,
        organization=organization,
        organization_role=role,
        is_active=True,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=person,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    if workspace_level is not None:
        WorkspaceMembership.no_workspace_objects.create(
            user=person,
            workspace=workspace,
            role=Level.to_ws_role(workspace_level),
            level=workspace_level,
            organization_membership=membership,
            is_active=True,
        )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=person)
    client.set_workspace(workspace)
    return client


@pytest.mark.usefixtures("own_server")
@pytest.mark.parametrize(
    ("name", "a_level", "b_level"),
    [
        ("unchanged", Level.WORKSPACE_ADMIN, Level.WORKSPACE_VIEWER),
        ("another workspace role", Level.WORKSPACE_ADMIN, Level.WORKSPACE_MEMBER),
        ("one workspace less", None, Level.WORKSPACE_VIEWER),
    ],
)
def test_the_page_renews_an_invitation(
    auth_client,
    workspace,
    workspace_b,
    invite,
    sent,
    commit_callbacks,
    name,
    a_level,
    b_level,
):
    old_link = _listed_link(auth_client)
    assert _open(old_link).status_code == status.HTTP_200_OK
    invited_at = invite.created_at

    with commit_callbacks():
        answer = auth_client.post(
            RESEND_URL,
            _page_body(name, invite, workspace, workspace_b),
            format="json",
        )

    assert answer.status_code == status.HTTP_200_OK, answer.json()
    assert answer.json()["result"] == {"message": RENEWED}
    assert sent == []
    invite.refresh_from_db()
    assert invite.created_at > invited_at
    refused = _open(old_link)
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json()["result"] == "Invitation link is invalid or has expired."

    new_link = _listed_link(auth_client)
    accepted = APIClient().post(
        _accept_url(new_link),
        {"new_password": PASSWORD, "repeat_password": PASSWORD},
        format="json",
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    seats = dict(
        WorkspaceMembership._base_manager.filter(
            user__email=EMAIL, is_active=True, deleted=False
        ).values_list("workspace_id", "level")
    )
    expected = {workspace.id: a_level, workspace_b.id: b_level}
    assert seats == {ws: level for ws, level in expected.items() if level is not None}


@pytest.mark.usefixtures("own_server")
@pytest.mark.parametrize("more", [{}, {"workspace_access": None}])
def test_neither_field_works_as_before(
    auth_client, invite, sent, commit_callbacks, more
):
    link = _listed_link(auth_client)
    offered = invite.workspace_access

    with commit_callbacks():
        answer = auth_client.post(
            RESEND_URL,
            {"invite_id": str(invite.id), "org_level": Level.VIEWER, **more},
            format="json",
        )

    assert answer.status_code == status.HTTP_200_OK, answer.json()
    assert answer.json()["result"]["message"] == "Invite resent successfully."
    assert sent == [EMAIL]
    invite.refresh_from_db()
    assert invite.workspace_access == offered
    assert _open(link).status_code == status.HTTP_200_OK


def test_other_workspaces_go_out_with_the_email(
    auth_client, organization, workspace_b, invite, sent, commit_callbacks
):
    with (
        patch("tfc.ee_gating.is_oss", return_value=False),
        commit_callbacks(),
    ):
        answer = auth_client.post(
            RESEND_URL,
            {
                "invite_id": str(invite.id),
                "workspace_access": [{"workspace_id": str(workspace_b.id)}],
            },
            format="json",
        )

    assert answer.status_code == status.HTTP_200_OK, answer.json()
    assert answer.json()["result"]["message"] == "Invite resent successfully."
    assert sent == [EMAIL]
    invite.refresh_from_db()
    offered = [{"workspace_id": str(workspace_b.id), "level": Level.WORKSPACE_VIEWER}]
    assert invite.workspace_access == offered
    entry = AuditLog.objects.get(organization=organization, action="invite.resent")
    assert entry.changes == {"email": EMAIL, "workspace_access": offered}


@pytest.mark.usefixtures("own_server")
def test_the_audit_log_names_a_changed_role(auth_client, organization, invite, sent):
    for level in (Level.MEMBER, Level.MEMBER):
        answer = auth_client.post(
            RESEND_URL,
            {"invite_id": str(invite.id), "org_level": level, "send_email": False},
            format="json",
        )
        assert answer.status_code == status.HTTP_200_OK, answer.json()
    entries = AuditLog.objects.filter(
        organization=organization, action="invite.resent"
    ).order_by("created_at")
    # The second renewal changed no invitation grant.
    assert [entry.changes or None for entry in entries] == [
        {"email": EMAIL, "level": Level.MEMBER},
        {"email": EMAIL},
    ]


@pytest.mark.usefixtures("own_server")
def test_nobody_offers_more_than_with_a_first_invitation(
    organization, workspace, workspace_b, user, auth_client, sent, commit_callbacks
):
    """The same four offers, as a first invitation and as a renewal, get the same
    answer, and a refused renewal changes nothing."""
    elsewhere = Workspace.objects.create(
        name="Theirs",
        organization=Organization.objects.create(name="Another company"),
        is_active=True,
        created_by=user,
    )
    admin = _client(
        organization, workspace, "admin@renew.example.com", "Admin", Level.ADMIN
    )
    ws_admin = _client(
        organization,
        workspace,
        "wsadmin@renew.example.com",
        "Member",
        Level.MEMBER,
        Level.WORKSPACE_ADMIN,
    )
    member = Level.WORKSPACE_MEMBER
    pending = OrganizationInvite.objects.create(
        organization=organization,
        target_email=EMAIL,
        level=Level.VIEWER,
        workspace_access=[{"workspace_id": str(workspace.id), "level": member}],
        invited_by=user,
        status=InviteStatus.PENDING,
    )
    before = (pending.level, pending.workspace_access, pending.created_at)
    offers = [
        (admin, elsewhere, member, 400, "Workspace not found in organization."),
        (ws_admin, elsewhere, member, 400, "Workspace not found in organization."),
        (
            ws_admin,
            workspace_b,
            member,
            403,
            "You do not have workspace admin access to one or more specified "
            "workspaces.",
        ),
        (
            ws_admin,
            workspace,
            Level.WORKSPACE_ADMIN,
            403,
            "You cannot assign a workspace role at or above your own level.",
        ),
    ]
    for client, offered, level, code, words in offers:
        access = [{"workspace_id": str(offered.id), "level": level}]
        renewed = client.post(
            RESEND_URL,
            {
                "invite_id": str(pending.id),
                "workspace_access": access,
                "send_email": False,
            },
            format="json",
        )
        invited = client.post(
            INVITE_URL,
            {
                "emails": ["first@renew.example.com"],
                "org_level": Level.VIEWER,
                "workspace_access": access,
            },
            format="json",
        )
        assert (renewed.status_code, renewed.json()["result"]) == (code, words)
        assert (invited.status_code, invited.json()["result"]) == (code, words)
        # The page shows such a sentence, and its own words where a field is named.
        assert "attr" not in renewed.json()
    pending.refresh_from_db()
    assert (pending.level, pending.workspace_access, pending.created_at) == before
    assert sent == []


@pytest.mark.usefixtures("own_server")
def test_an_admin_does_not_change_an_offer_at_their_own_level(
    organization, workspace, workspace_b, user, sent
):
    admin = _client(
        organization, workspace, "admin@renew.example.com", "Admin", Level.ADMIN
    )
    pending = OrganizationInvite.objects.create(
        organization=organization,
        target_email=EMAIL,
        level=Level.ADMIN,
        workspace_access=[],
        invited_by=user,
        status=InviteStatus.PENDING,
    )
    access = [{"workspace_id": str(workspace_b.id), "level": Level.WORKSPACE_MEMBER}]
    for more, code in (({}, 200), ({"workspace_access": access}, 403)):
        for org_level in ({}, {"org_level": Level.VIEWER}):
            answer = admin.post(
                RESEND_URL,
                {
                    "invite_id": str(pending.id),
                    "send_email": False,
                    **org_level,
                    **more,
                },
                format="json",
            )
            # A lower level is another offer, too.
            assert answer.status_code == (403 if org_level else code), answer.json()
    pending.refresh_from_db()
    assert (pending.level, pending.workspace_access) == (Level.ADMIN, [])


@pytest.mark.usefixtures("own_server")
def test_a_person_with_an_account_keeps_their_password(
    auth_client, organization, workspace, sent, commit_callbacks
):
    """Somebody who works in another organization of this server signs in as
    before, and no link to a new password is made for them."""
    person = User.objects.create_user(
        email=EMAIL,
        password=PASSWORD,
        name="Has an account",
        organization=Organization.objects.create(name="Their company"),
        is_active=True,
    )
    with commit_callbacks():
        auth_client.post(
            INVITE_URL,
            {
                "emails": [EMAIL],
                "org_level": Level.VIEWER,
                "workspace_access": [{"workspace_id": str(workspace.id)}],
            },
            format="json",
        )
    sent.clear()
    pending = OrganizationInvite.objects.get(
        organization=organization, target_email=EMAIL
    )

    with commit_callbacks(), MAIL:
        answer = _renew(auth_client, pending)
    assert answer == {"message": SEND_THE_EMAIL, "can_send_email": True}
    assert sent == []

    # What the page's button sends.
    with commit_callbacks():
        auth_client.post(RESEND_URL, {"invite_id": str(pending.id)}, format="json")
    assert sent == [EMAIL]

    # Where no email goes out, nothing but email helps: a new invitation has no
    # link either.
    with commit_callbacks(), NO_MAIL:
        assert _renew(auth_client, pending) == {"message": ONLY_BY_EMAIL}
        assert _invited_again(auth_client, pending, workspace) == []
    person.refresh_from_db()
    assert person.check_password(PASSWORD)


@pytest.mark.usefixtures("own_server", "sent")
def test_a_renewal_without_a_link_says_how_the_person_gets_one(
    auth_client, organization, workspace, user, commit_callbacks
):
    """An old invitation without an account."""
    pending = OrganizationInvite.objects.create(
        organization=organization,
        target_email=EMAIL,
        level=Level.VIEWER,
        workspace_access=[{"workspace_id": str(workspace.id), "level": 1}],
        invited_by=user,
        status=InviteStatus.PENDING,
    )
    with commit_callbacks(), NO_MAIL:
        assert _renew(auth_client, pending) == {"message": INVITE_AGAIN}
        links = _invited_again(auth_client, pending, workspace)
    assert [_open(link).status_code for link in links] == [status.HTTP_200_OK]


@pytest.mark.usefixtures("own_server", "sent")
def test_below_admin_the_words_tell_nothing_about_the_person(
    organization, workspace, user
):
    ws_admin = _client(
        organization,
        workspace,
        "wsadmin@renew.example.com",
        "Member",
        Level.MEMBER,
        Level.WORKSPACE_ADMIN,
    )
    User.objects.create_user(
        email="known@renew.example.com",
        password=PASSWORD,
        name="Has an account",
        organization=Organization.objects.create(name="Their company"),
        is_active=True,
    )
    answers = []
    for address in ("known@renew.example.com", "unknown@renew.example.com"):
        pending = OrganizationInvite.objects.create(
            organization=organization,
            target_email=address,
            level=Level.VIEWER,
            workspace_access=[{"workspace_id": str(workspace.id), "level": 1}],
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        with MAIL:
            answers.append(_renew(ws_admin, pending))
    assert answers[0] == answers[1]
    assert set(answers[0]) == {"message"}


@pytest.mark.usefixtures("own_server")
def test_an_account_that_was_in_use_is_refused_and_keeps_its_password(
    auth_client, organization, user, sent
):
    person = User.objects.create_user(
        email=EMAIL,
        password=PASSWORD,
        name="Was here",
        organization=organization,
        is_active=False,
    )
    User.objects.filter(pk=person.pk).update(activated_at=timezone.now())
    pending = OrganizationInvite.objects.create(
        organization=organization,
        target_email=EMAIL,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=user,
        status=InviteStatus.PENDING,
    )

    answer = auth_client.post(
        RESEND_URL,
        {"invite_id": str(pending.id), "send_email": False},
        format="json",
    )

    assert answer.status_code == status.HTTP_400_BAD_REQUEST
    assert answer.json()["result"] == "This email address cannot be invited."
    person.refresh_from_db()
    assert person.check_password(PASSWORD)


@pytest.mark.usefixtures("own_server")
@pytest.mark.parametrize("names_workspaces", [True, False])
def test_an_offer_that_changed_in_the_meantime_is_checked_again(
    organization, workspace, workspace_b, user, sent, names_workspaces
):
    admin = _client(
        organization, workspace, "admin@renew.example.com", "Admin", Level.ADMIN
    )
    pending = OrganizationInvite.objects.create(
        organization=organization,
        target_email=EMAIL,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=user,
        status=InviteStatus.PENDING,
    )

    def owner_is_faster(address):
        OrganizationInvite.objects.filter(pk=pending.pk).update(level=Level.OWNER)
        return resolve_invite_account(address)

    with patch(
        "accounts.views.rbac_views.resolve_invite_account", side_effect=owner_is_faster
    ):
        answer = admin.post(
            RESEND_URL,
            {
                "invite_id": str(pending.id),
                "org_level": Level.VIEWER,
                "send_email": False,
                **(
                    {"workspace_access": [{"workspace_id": str(workspace_b.id)}]}
                    if names_workspaces
                    else {}
                ),
            },
            format="json",
        )

    assert answer.status_code == status.HTTP_403_FORBIDDEN, answer.json()
    pending.refresh_from_db()
    assert (pending.level, pending.workspace_access) == (Level.OWNER, [])


def test_a_wrong_field_is_named_apart_from_the_words(auth_client, invite):
    answer = auth_client.post(
        RESEND_URL, {"invite_id": str(invite.id), "colour": "red"}, format="json"
    )
    assert answer.status_code == status.HTTP_400_BAD_REQUEST
    assert answer.json()["attr"] == "colour"


@pytest.fixture
def mailed():
    """The link of each email, by the organization that sent it."""
    links = {}

    def helper(_subject, _template, context, _to):
        links[context["org_name"]] = context["invite_link"]

    with patch("accounts.utils.email_helper", side_effect=helper):
        yield links


@pytest.fixture
def neighbour(db):
    """Another organization of the same server, with an owner and a workspace."""
    organization = Organization.objects.create(name="Neighbour")
    owner = User.objects.create_user(
        email="owner@neighbour.example.com",
        password=PASSWORD,
        name="Owner",
        organization=organization,
        organization_role="Owner",
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=owner,
        organization=organization,
        defaults={"role": "Owner", "level": Level.OWNER, "is_active": True},
    )
    workspace = Workspace.objects.create(
        name="Neighbour", organization=organization, is_active=True, created_by=owner
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=owner)
    client.set_workspace(workspace)
    return client, organization, workspace


def _invite_from(neighbour, commit_callbacks):
    client, organization, workspace = neighbour
    with commit_callbacks():
        answer = client.post(
            INVITE_URL,
            {
                "emails": [EMAIL],
                "org_level": Level.VIEWER,
                "workspace_access": [{"workspace_id": str(workspace.id)}],
            },
            format="json",
        )
    assert answer.json()["result"]["invited"] == [EMAIL], answer.json()
    return OrganizationInvite.objects.get(
        organization=organization, status=InviteStatus.PENDING
    )


def _accept(link):
    return APIClient().post(
        _accept_url(link),
        {"new_password": PASSWORD, "repeat_password": PASSWORD},
        format="json",
    )


@pytest.mark.usefixtures("own_server")
@pytest.mark.parametrize("how", ["renewed", "invited once more"])
def test_a_link_that_another_organization_mailed_stays_when_this_one_replaces_its_own(
    auth_client, workspace, invite, mailed, neighbour, commit_callbacks, how
):
    offer = _invite_from(neighbour, commit_callbacks)
    theirs, ours = mailed["Neighbour"], _listed_link(auth_client)
    # Its own renewal ends neither, and it is shown no link of an account from elsewhere.
    assert _renew(neighbour[0], offer) != {"message": RENEWED}
    rows = neighbour[0].get(MEMBERS_URL).json()["result"]["results"]
    assert EMAIL in [row["email"] for row in rows]
    assert not [row for row in rows if row.get("invite_link")]
    assert _open(theirs).status_code == _open(ours).status_code == status.HTTP_200_OK

    if how == "renewed":
        _renew(auth_client, invite)
    else:
        assert len(_invited_again(auth_client, invite, workspace)) == 1

    assert _open(ours).status_code == status.HTTP_400_BAD_REQUEST
    assert _open(theirs).status_code == status.HTTP_200_OK
    # It opens the account once, and no other time.
    assert _accept(theirs).status_code == status.HTTP_200_OK
    assert _accept(theirs).status_code == status.HTTP_400_BAD_REQUEST
    assert _open(theirs).status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.usefixtures("own_server")
def test_a_link_that_another_organization_mailed_ends_with_its_invitation(
    invite, mailed, neighbour, commit_callbacks
):
    client, organization, _ = neighbour
    offer = _invite_from(neighbour, commit_callbacks)
    link = mailed["Neighbour"]
    assert _open(link).status_code == status.HTTP_200_OK

    # Nobody makes one for another offer, account or time out of it.
    third = OrganizationInvite.objects.create(
        organization=Organization.objects.create(name="Third"),
        target_email=EMAIL,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=offer.invited_by,
        status=InviteStatus.PENDING,
    )
    head, token = link.rsplit("/", 1)
    for wrong in (
        token.replace(offer.pk.hex, third.pk.hex),
        token.replace(offer.pk.hex, invite.pk.hex),
        token.replace(offer.pk.hex, "no-offer"),
        token[:-1] + ("a" if token[-1] != "a" else "b"),
        token.split("-", 2)[-1],
        "other-",
        "other--",
    ):
        assert _open(f"{head}/{wrong}").status_code == status.HTTP_400_BAD_REQUEST
        assert not invite_token_generator.check_token(
            User.objects.get(email=EMAIL), wrong
        )

    # Nor does it open an account that was used, or that has moved to that organization.
    account = User.objects.filter(email=EMAIL)
    home = account.get().organization
    for later, before in (
        ({"last_login": timezone.now()}, {"last_login": None}),
        ({"organization": organization}, {"organization": home}),
    ):
        account.update(**later)
        assert _open(link).status_code == status.HTTP_400_BAD_REQUEST
        account.update(**before)
        assert _open(link).status_code == status.HTTP_200_OK

    client.delete(CANCEL_URL, {"invite_id": str(offer.id)}, format="json")
    assert _open(link).status_code == status.HTTP_400_BAD_REQUEST


def _renew_at_the_older_address(client):
    """The link in the email that it sends."""
    with patch("accounts.views.workspace_management.email_helper") as mail:
        answer = client.post(
            OLDER_RESEND_URL,
            {"user_id": str(User.objects.get(email=EMAIL).pk)},
            format="json",
        )
    assert answer.status_code == status.HTTP_200_OK, answer.json()
    context = mail.call_args.args[2]
    return f"https://any.example/{context['uid']}/{context['token']}"


@pytest.mark.usefixtures("own_server")
def test_the_older_address_renews_only_the_invitation_of_its_own_organization(
    auth_client, invite, mailed, neighbour, commit_callbacks
):
    _invite_from(neighbour, commit_callbacks)
    theirs, ours = mailed["Neighbour"], _listed_link(auth_client)

    their_second = _renew_at_the_older_address(neighbour[0])
    for link in (ours, theirs, their_second):
        assert _open(link).status_code == status.HTTP_200_OK

    our_second = _renew_at_the_older_address(auth_client)
    assert _open(ours).status_code == status.HTTP_400_BAD_REQUEST
    for link in (our_second, theirs, their_second):
        assert _open(link).status_code == status.HTTP_200_OK

    assert _open(our_second).json()["org_name"] == invite.organization.name
    assert _open(their_second).json()["org_name"] == "Neighbour"


def test_on_the_hosted_product_the_older_address_mails_a_link_that_outlives_new_terms(
    auth_client, invite
):
    link = _renew_at_the_older_address(auth_client)
    OrganizationInvite.objects.filter(pk=invite.pk).update(level=Level.MEMBER)
    assert _open(link).status_code == status.HTTP_200_OK


@pytest.mark.usefixtures("own_server")
@pytest.mark.parametrize("link_of", ["before", "renewed", "invited once more"])
def test_a_link_that_another_organization_mailed_outlives_a_cancelled_invitation(
    auth_client, organization, invite, mailed, neighbour, commit_callbacks, link_of
):
    client, their_organization, their_workspace = neighbour
    offer = _invite_from(neighbour, commit_callbacks)
    auth_client.delete(CANCEL_URL, {"invite_id": str(invite.id)}, format="json")
    if link_of == "renewed":
        mailed["Neighbour"] = _renew_at_the_older_address(client)
    elif link_of == "invited once more":
        client.delete(CANCEL_URL, {"invite_id": str(offer.id)}, format="json")
        offer = _invite_from(neighbour, commit_callbacks)
    link = mailed["Neighbour"]

    preview = _open(link)
    assert preview.status_code == status.HTTP_200_OK, preview.json()
    assert preview.json()["org_name"] == "Neighbour"
    answer = _accept(link)
    assert answer.status_code == status.HTTP_200_OK, answer.json()
    assert answer.json()["org_name"] == "Neighbour"

    offer.refresh_from_db()
    invite.refresh_from_db()
    assert offer.status == InviteStatus.ACCEPTED
    assert invite.status == InviteStatus.CANCELLED
    person = User.objects.get(email=EMAIL)
    assert person.is_active and person.check_password(PASSWORD)
    assert person.organization == their_organization
    assert person.organization_role == "Viewer"
    assert person.get_membership_level(their_organization) == Level.VIEWER
    assert person.can_access_workspace(their_workspace)
    # The organization that cancelled let nobody in.
    assert person.get_membership_level(organization) is None
    assert person.get_organization_role(organization) is None

    session = APIClient()
    session.credentials(HTTP_AUTHORIZATION=f"Bearer {answer.json()['access']}")
    about = session.get("/accounts/user-info/")
    assert about.status_code == status.HTTP_200_OK, about.json()
    refused = session.get(MEMBERS_URL, HTTP_X_ORGANIZATION_ID=str(organization.pk))
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()


@pytest.mark.usefixtures("own_server")
def test_a_cancelled_invitation_to_a_workspace_lets_nobody_in_by_another_link(
    auth_client, organization, workspace, mailed, neighbour, commit_callbacks
):
    """The older address gives the workspace when it invites, not when accepted."""
    with (
        patch("accounts.views.workspace_management.email_helper"),
        commit_callbacks(),
    ):
        answer = auth_client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [EMAIL],
                "role": "workspace_member",
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )
    assert answer.status_code == status.HTTP_200_OK, answer.json()
    person = User.objects.get(email=EMAIL)
    assert person.organization == organization
    invite = OrganizationInvite.objects.get(organization=organization)
    _invite_from(neighbour, commit_callbacks)
    cancelled = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert cancelled.status_code == status.HTTP_200_OK, cancelled.json()

    accepted = _accept(mailed["Neighbour"])

    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    person = User.objects.get(email=EMAIL)
    assert person.organization == neighbour[1]
    assert person.get_membership_level(organization) is None
    assert not person.can_access_workspace(workspace)


@pytest.mark.usefixtures("own_server")
def test_a_link_lets_the_person_into_the_organization_that_mailed_it(
    auth_client, organization, invite, mailed, neighbour, commit_callbacks
):
    """The other invitation keeps waiting; the organization joined is the home."""
    offer = _invite_from(neighbour, commit_callbacks)
    # A home organization without a membership row grants by the old fields alone.
    OrganizationMembership._base_manager.filter(
        user__email=EMAIL, organization=organization
    ).delete()

    assert _accept(mailed["Neighbour"]).status_code == status.HTTP_200_OK

    offer.refresh_from_db()
    invite.refresh_from_db()
    assert offer.status == InviteStatus.ACCEPTED
    assert invite.status == InviteStatus.PENDING
    person = User.objects.get(email=EMAIL)
    assert person.get_membership_level(neighbour[1]) == Level.VIEWER
    assert person.get_membership_level(organization) is None

    # It can still be accepted, now by a person who has an account.
    auth_client.post(RESEND_URL, {"invite_id": str(invite.id)}, format="json")
    invite.refresh_from_db()
    invite.accept(person)
    assert person.get_membership_level(organization) == Level.VIEWER


@pytest.mark.usefixtures("own_server", "invite")
@pytest.mark.parametrize("one_inviter", [False, True])
def test_who_joins_by_another_organizations_link_counts_as_invited(
    user, mailed, neighbour, commit_callbacks, one_inviter
):
    """An invited person is not asked to set the organization up."""
    offer = _invite_from(neighbour, commit_callbacks)
    if one_inviter:
        OrganizationInvite.objects.filter(pk=offer.pk).update(invited_by=user)
        offer.refresh_from_db()

    accepted = _accept(mailed["Neighbour"])

    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    person = User.objects.get(email=EMAIL)
    assert person.organization == neighbour[1]
    assert person.invited_by_id == offer.invited_by_id
    session = APIClient()
    session.credentials(HTTP_AUTHORIZATION=f"Bearer {accepted.json()['access']}")
    about = session.get("/accounts/user-info/").json()
    assert about["get_started_completed"] is True
    checks = session.get("/accounts/first-checks/").json()["result"]
    assert checks and all(checks.values()), checks


@pytest.mark.usefixtures("own_server")
@pytest.mark.parametrize(
    ("account", "offered"),
    [(EMAIL.replace("invited", "Invited"), EMAIL), (EMAIL, EMAIL.upper())],
)
def test_a_listed_link_opens_when_the_address_differs_only_in_capital_letters(
    auth_client, invite, account, offered
):
    """Rows of an earlier version; a first invitation corrects the spelling."""
    User.objects.filter(email=EMAIL).update(email=account)
    OrganizationInvite.objects.filter(pk=invite.pk).update(target_email=offered)

    def listed():
        rows = auth_client.get(MEMBERS_URL).json()["result"]["results"]
        return [row["invite_link"] for row in rows if row.get("invite_link")]

    [old] = listed()
    assert _open(old).status_code == status.HTTP_200_OK

    assert _renew(auth_client, invite) == {"message": RENEWED}

    [new] = listed()
    assert _open(old).status_code == status.HTTP_400_BAD_REQUEST
    assert _accept(new).status_code == status.HTTP_200_OK
    assert User.objects.get(email=account).is_active


@pytest.mark.usefixtures("own_server")
def test_no_link_is_listed_that_would_not_open(auth_client, organization, invite):
    """Two accounts share the address but for its capital letters."""
    OrganizationInvite.objects.filter(pk=invite.pk).update(target_email=EMAIL.upper())
    User.objects.create(
        email=EMAIL.replace("invited", "Invited"),
        name="Other",
        organization=Organization.objects.create(name="Elsewhere"),
        is_active=False,
    )

    rows = auth_client.get(MEMBERS_URL).json()["result"]["results"]
    assert [row["invite_link"] for row in rows if row.get("invite_link")] == []
