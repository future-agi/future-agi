"""An invitation link mailed before invitations were bound to one invite.

Those links carry the account's password-reset token (a base36 timestamp, a
dash and a hex hash) instead of a signed invitation. The accept endpoint
refuses such a token with the same status as every other refusal and one
sentence of its own that tells the person what to do next. The sentence is
chosen from the token alone, before the account id is read or any row is
looked up, so the answer is the same bytes whether the account exists, has a
pending invitation, or the account id does not decode at all. A refusal writes
nothing. A token of any other shape keeps the existing refusal, and a valid
signed link is still accepted.
"""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.auth_token import AuthToken
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invitation_links import (
    make_invitation_token,
    read_invitation_token,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

LEGACY = (
    "This invitation link is from before an update. "
    "Ask the person who invited you to send it again."
)
REFUSAL = (
    "This invitation link is invalid or has expired. "
    "Ask the person who invited you to send it again from Settings > Members."
)
PASSWORD = "LegacyInvite-Valid-Password123!"
METHODS = ("GET", "POST")

# Pre-update link shapes: a base36 timestamp, a dash and a hex hash.
LEGACY_SHAPED = {
    "short-hash": "c0ffee-" + "0123456789abcdef0123",  # 20 hex
    "long-hash": "1" * 13 + "-" + "a" * 40,  # 13 base36, 40 hex
}

# Tokens that are neither signed invitations nor the pre-update shape.
GARBAGE = {
    "word": "garbage",
    "words-with-dashes": "definitely-not-valid",
    "hash-19-hex": "c0ffee-" + "0" * 19,
    "hash-41-hex": "c0ffee-" + "0" * 41,
    "uppercase-hex": "c0ffee-" + "ABCDEF0123456789ABCD",
    "prefix-14-chars": "a" * 14 + "-" + "0" * 20,
    "no-prefix": "-" + "0" * 20,
    "two-dashes": "c0ffee-" + "0" * 20 + "-1",
    "colon": "c0ffee:" + "0" * 20,
    "signed-looking-colon": "c0ffee-" + "0" * 20 + ":abc",
}


@pytest.fixture(autouse=True)
def isolated_auth_cache(settings, monkeypatch):
    # A private in-memory cache, so a refusal can be shown to leave every
    # cache key untouched. External analytics are inert.
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    monkeypatch.setenv("POSTHOG_API_KEY", "")
    from analytics.posthog_util import posthog_tracker

    monkeypatch.setattr(posthog_tracker, "client", None)
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"invite-legacy-{uuid4()}",
            "TIMEOUT": None,
        }
    }
    yield
    cache.clear()


def _snapshot():
    models = {
        "users": User,
        "invites": OrganizationInvite,
        "org_memberships": OrganizationMembership,
        "workspace_memberships": WorkspaceMembership,
        "auth_tokens": AuthToken,
    }
    rows = {
        name: list(model._base_manager.order_by("pk").values())
        for name, model in models.items()
    }
    rows["cache_values"] = deepcopy(dict(cache._cache))
    return rows


def _uid(value):
    return urlsafe_base64_encode(force_bytes(value))


def _accept_url(uid, token):
    return f"/accounts/accept-invitation/{uid}/{token}/"


def _request(method, url):
    client = APIClient()  # Signed out: no bearer, no session.
    if method == "GET":
        return client.get(url)
    return client.post(
        url,
        {"new_password": PASSWORD, "repeat_password": PASSWORD},
        format="json",
    )


def _refused_without_writes(method, url):
    before = _snapshot()
    response = _request(method, url)
    assert _snapshot() == before, "a refused invitation link wrote something"
    assert response.status_code == 400
    assert "access" not in response.json()
    assert "refresh" not in response.json()
    return response


def _inactive_user(org, email):
    return User.objects.create_user(
        email=email,
        name="Legacy invitee",
        password="Original-Password123!",
        organization=org,
        is_active=False,
    )


@pytest.fixture
def pending_invitation():
    org = Organization.objects.create(name="Legacy invitation org")
    user = _inactive_user(org, "legacy-invite@example.test")
    workspace = Workspace.objects.create(
        name="Invited workspace", organization=org, created_by=user, is_default=True
    )
    membership = OrganizationMembership.objects.create(
        user=user,
        organization=org,
        level=Level.MEMBER,
        role=OrganizationRoles.MEMBER,
        is_active=False,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        level=Level.WORKSPACE_MEMBER,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=user.email,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(workspace.pk), "level": Level.WORKSPACE_MEMBER}
        ],
    )
    return user, invite, workspace


@pytest.mark.parametrize("method", METHODS)
def test_mailed_password_reset_token_gets_the_update_sentence(
    pending_invitation, method
):
    user, _, _ = pending_invitation
    token = default_token_generator.make_token(user)
    url = _accept_url(_uid(user.pk), token)

    response = _refused_without_writes(method, url)

    assert response.json()["message"] == LEGACY
    user.refresh_from_db()
    assert user.is_active is False


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("shape", sorted(LEGACY_SHAPED))
def test_every_legacy_shape_gets_the_update_sentence(pending_invitation, method, shape):
    user, _, _ = pending_invitation
    url = _accept_url(_uid(user.pk), LEGACY_SHAPED[shape])

    response = _refused_without_writes(method, url)

    assert response.json()["message"] == LEGACY


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("kind", sorted(GARBAGE))
def test_other_tokens_keep_the_existing_refusal(pending_invitation, method, kind):
    user, _, _ = pending_invitation
    token = GARBAGE[kind]
    with pytest.raises(ValueError, match="Invalid invitation."):
        read_invitation_token(token, str(user.pk))
    url = _accept_url(_uid(user.pk), token)

    response = _refused_without_writes(method, url)

    assert response.json()["message"] == REFUSAL


def test_the_answer_is_the_same_whoever_the_link_names(pending_invitation):
    user, _, _ = pending_invitation
    token = default_token_generator.make_token(user)
    without_invite = _inactive_user(user.organization, "legacy-no-invite@example.test")
    account_ids = {
        "account-with-pending-invite": _uid(user.pk),
        "account-without-invite": _uid(without_invite.pk),
        "no-such-account": _uid(uuid4()),
        "account-id-not-an-id": _uid("not-an-account-id"),
        "account-id-not-base64": "bad",
    }

    for method in METHODS:
        answers = {}
        for name, uid in account_ids.items():
            response = _refused_without_writes(method, _accept_url(uid, token))
            answers[name] = (
                response.status_code,
                response["Content-Type"],
                response.content,
            )
        assert len(set(answers.values())) == 1, (method, answers)
        assert LEGACY.encode() in answers["no-such-account"][2]


def test_the_sentence_is_chosen_before_any_lookup(
    pending_invitation, django_assert_num_queries
):
    from accounts.views.signup import _accept_invitation_mail

    user, _, _ = pending_invitation
    token = default_token_generator.make_token(user)
    for uid in (_uid(user.pk), _uid(uuid4()), "bad"):
        request = SimpleNamespace(
            method="POST",
            headers={},
            user=AnonymousUser(),
            validated_data={"new_password": PASSWORD, "repeat_password": PASSWORD},
        )
        with django_assert_num_queries(0):
            response = _accept_invitation_mail(request, uid, token)
        assert response.status_code == 400
        assert response.data["message"] == LEGACY


def test_a_signed_invitation_is_never_taken_for_a_legacy_link(pending_invitation):
    user, invite, _ = pending_invitation
    token = make_invitation_token(user, invite)
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")

    response = _refused_without_writes("GET", _accept_url(_uid(user.pk), tampered))

    assert response.json()["message"] == REFUSAL


def test_valid_invitation_is_still_accepted(pending_invitation):
    user, invite, workspace = pending_invitation
    url = _accept_url(_uid(user.pk), make_invitation_token(user, invite))

    preview = _request("GET", url)
    assert preview.status_code == 200
    assert preview.data["valid"] is True
    assert preview.data["email"] == user.email

    response = _request("POST", url)
    assert response.status_code == 200
    assert response.data["access"]
    assert response.data["refresh"]
    user.refresh_from_db()
    invite.refresh_from_db()
    assert user.is_active is True
    assert user.check_password(PASSWORD)
    assert invite.status == InviteStatus.ACCEPTED
    assert WorkspaceMembership._base_manager.get(
        user=user, workspace=workspace
    ).is_active
