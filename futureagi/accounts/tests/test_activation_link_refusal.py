"""Every bad account activation link gets one and the same answer.

A uid that cannot be read, names no account here, or names someone else is
answered exactly like a bad or already used token for a real account, so the
endpoint does not tell an anonymous caller which accounts exist. The account
is read only once the link's token checks out, and a refused link leaves the
genuine one usable.
"""

import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

from accounts.models import User
from accounts.views.signup import account_activation_token

INVALID_LINK = "Activation link is invalid or has expired."
MALFORMED_UIDS = ["a", "_w", "bm90LWEtdXVpZA", "4piD", "bnVsbA"]
WRONG_TOKEN = "any-token"

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture(autouse=True)
def _fresh_cache():
    # The per-IP activation limit lives in the cache; start every test clean.
    cache.clear()
    yield
    cache.clear()


def _pending_account(label):
    return User.objects.create_user(
        email=f"activate-{label}-{uuid.uuid4().hex[:8]}@test.com",
        password="testpassword123",
        name="Pending Account",
        is_active=False,
    )


def _uid_of(account_id):
    return urlsafe_base64_encode(force_bytes(account_id))


def _activate(client, uid, token):
    return client.get(f"/accounts/activate/{uid}/{token}/")


def _raw(response):
    return response.status_code, response.content


def _bad_token_answer(client, account):
    """What a real pending account's uid gets with a token that is not valid."""
    response = _activate(client, _uid_of(account.pk), WRONG_TOKEN)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["message"] == INVALID_LINK
    return response


def _assert_pending(*accounts):
    for account in accounts:
        account.refresh_from_db()
        assert account.is_active is False


class TestUnknownAccountGetsTheBadLinkAnswer:
    @pytest.mark.parametrize(
        "kind",
        [
            "unknown_uid_wrong_token",
            "unknown_uid_token_signed_for_that_id",
            "unknown_uid_live_token",
        ],
    )
    def test_unknown_uid_answers_like_a_bad_token(self, api_client, db, kind):
        account = _pending_account("unknown")
        reference = _bad_token_answer(api_client, account)
        missing = uuid.uuid4()
        if kind == "unknown_uid_wrong_token":
            token = WRONG_TOKEN
        elif kind == "unknown_uid_token_signed_for_that_id":
            # A well-formed token for an id that has no account row.
            token = account_activation_token.make_token(
                User(id=missing, is_active=False)
            )
        else:
            token = account_activation_token.make_token(account)

        response = _activate(api_client, _uid_of(missing), token)

        assert _raw(response) == _raw(reference)
        _assert_pending(account)

    def test_unknown_uid_answer_names_no_account(self, api_client, db):
        missing = uuid.uuid4()

        response = _activate(api_client, _uid_of(missing), WRONG_TOKEN)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.content.decode().lower()
        assert "does not exist" not in body
        assert str(missing) not in body


def test_bad_token_is_refused_before_any_account_read(api_client, db):
    account = _pending_account("noread")
    uid = _uid_of(account.pk)

    with patch("accounts.views.signup.User") as accounts:
        response = _activate(api_client, uid, WRONG_TOKEN)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["message"] == INVALID_LINK
    assert accounts.mock_calls == []
    _assert_pending(account)


class TestEveryBadLinkGetsOneAnswer:
    @pytest.mark.parametrize("bad_uid", MALFORMED_UIDS)
    def test_malformed_uid_answers_like_a_bad_token(self, api_client, db, bad_uid):
        account = _pending_account("malformed")
        reference = _bad_token_answer(api_client, account)
        live_token = account_activation_token.make_token(account)

        response = _activate(api_client, bad_uid, live_token)

        assert _raw(response) == _raw(reference)
        _assert_pending(account)

    def test_foreign_uid_answers_like_a_bad_token(self, api_client, db):
        account = _pending_account("owner")
        other = _pending_account("other")
        reference = _bad_token_answer(api_client, account)
        live_token = account_activation_token.make_token(account)

        response = _activate(api_client, _uid_of(other.pk), live_token)

        assert _raw(response) == _raw(reference)
        _assert_pending(account, other)

    def test_used_link_answers_like_a_bad_token(self, api_client, db):
        account = _pending_account("used")
        other = _pending_account("reference")
        reference = _bad_token_answer(api_client, other)
        uid = _uid_of(account.pk)
        token = account_activation_token.make_token(account)
        first = _activate(api_client, uid, token)
        assert first.status_code == status.HTTP_200_OK, first.content

        response = _activate(api_client, uid, token)

        assert _raw(response) == _raw(reference)

    def test_refused_links_leave_the_genuine_link_usable(self, api_client, db):
        account = _pending_account("genuine")
        uid = _uid_of(account.pk)
        token = account_activation_token.make_token(account)
        for bad_uid, bad_token in (
            (_uid_of(uuid.uuid4()), token),
            (MALFORMED_UIDS[0], token),
            (uid, WRONG_TOKEN),
        ):
            refused = _activate(api_client, bad_uid, bad_token)
            assert refused.status_code == status.HTTP_400_BAD_REQUEST
        _assert_pending(account)

        response = _activate(api_client, uid, token)

        assert response.status_code == status.HTTP_200_OK, response.content
        account.refresh_from_db()
        assert account.is_active is True
