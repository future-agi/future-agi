"""A password reset, a password change, an accepted and a resent invitation while the
cache goes away.

After the commit the person is told that it worked, and what was signed in before is
refused by the database, also when the cache comes back with its old entries. Before
the commit nothing is changed and the answer says so.
"""

import json
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache, caches
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from accounts.authentication import (
    access_token_cache_digest,
    decrypt_message,
    generate_encrypted_message,
)
from accounts.invite_tokens import invite_token_generator
from accounts.models import OrganizationInvite, User
from accounts.models.auth_token import PASSWORD_RESET_PURPOSE, AuthToken, AuthTokenType
from accounts.models.organization_invite import InviteStatus
from accounts.services import two_factor_challenge
from accounts.services.cache_after_commit import cache_after_commit
from accounts.services.recovery_service import generate_recovery_codes
from accounts.services.token_service import _mint, issue_tokens
from accounts.services.two_factor_challenge import create_challenge, validate_challenge
from tfc.constants.levels import Level

OLD = "testpassword123"
NEW = "Synthetic-Pass-7314!"
CACHE_METHODS = ("get", "set", "add", "incr", "delete", "get_many", "delete_many")


@pytest.fixture(autouse=True)
def _empty_cache():
    cache.clear()
    yield
    cache.clear()


def _error(cause):
    error = ConnectionInterrupted(connection=None)
    error.__cause__ = cause("synthetic")
    return error


class _Cache:
    """The cache of the server, which can go away and come back as it was."""

    def __init__(self, cause):
        self.error = _error(cause)
        self.patches = []
        self.asked = []

    def go_away(self):
        def fail(name):
            def method(*args, **kwargs):
                self.asked.append(name)
                raise self.error

            return method

        for name in CACHE_METHODS:
            patched = patch.object(type(caches["default"]), name, fail(name))
            patched.start()
            self.patches.append(patched)

    def come_back(self):
        while self.patches:
            self.patches.pop().stop()


class _SignedInBefore:
    """What the old password opened: a session, and a sign-in that waits for its
    second factor."""

    def __init__(self, account):
        self.account = account
        self.recovery_codes = generate_recovery_codes(account)
        if account.is_active:
            tokens = issue_tokens(account, accept_invites=False)
            self.access, self.refresh = tokens["access"], tokens["refresh"]
        else:
            # An account with a refresh token counts as active before, and is no
            # longer invited.
            self.access, self.refresh = _mint(account, AuthTokenType.ACCESS, 600), None
        self.waiting = None

    def pass_the_first_factor(self):
        self.waiting = create_challenge(self.account, ["totp"])

    def put_back_into_the_cache(self):
        cache.set(
            f"access_token_{decrypt_message(self.access)['id']}",
            {
                "token_digest": access_token_cache_digest(self.access),
                "user": self.account,
                "non_saml_v1": True,
            },
            timeout=600,
        )


def _assert_asked_once(away):
    """One wait after the commit, not one for each entry."""
    assert away.asked.count("set") == 1
    assert "delete_many" not in away.asked


def _user_info(client, access):
    return client.get("/accounts/user-info/", HTTP_AUTHORIZATION=f"Bearer {access}")


def _refresh(client, refresh):
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        return client.post(
            "/accounts/token/refresh/", {"refresh": refresh}, format="json"
        )


def _second_factor(client, challenge, code):
    return client.post(
        "/accounts/2fa/verify/recovery/",
        {"challenge_token": challenge, "code": code},
        format="json",
    )


def _assert_the_old_is_refused(client, before):
    before.put_back_into_the_cache()
    assert _user_info(client, before.access).status_code == 401
    if before.refresh:
        assert _refresh(client, before.refresh).status_code == 400

    # The cache alone still believes the waiting sign-in.
    assert validate_challenge(before.waiting, count_attempt=False) is not None
    refused = _second_factor(client, before.waiting, before.recovery_codes[0])
    assert refused.status_code == 400, refused.content
    assert "Credentials changed; sign in again." in refused.content.decode()

    # The same code opens a sign-in that was begun with the new password.
    now = User.objects.get(pk=before.account.pk)
    begun = create_challenge(now, ["totp"])
    passed = _second_factor(client, begun, before.recovery_codes[0])
    assert passed.status_code == 200, passed.content


@contextmanager
def _cache_goes_away_after_the_mark(where, before, cause=RedisTimeoutError):
    """The mark inside the transaction is written. Then a sign-in is begun, and the
    cache is gone until the answer is out."""
    server_cache = _Cache(cause)
    real = two_factor_challenge.invalidate_challenges
    calls = []

    def mark(user):
        calls.append(user.pk)
        real(user)
        if len(calls) == 1:
            before.pass_the_first_factor()
            server_cache.go_away()

    with patch(where, mark):
        try:
            yield server_cache
        finally:
            server_cache.come_back()
    assert len(calls) == 2


def _reset(client, account):
    row = AuthToken.objects.create(
        user=account,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message(
        {
            "user_id": str(account.id),
            "id": str(row.id),
            "purpose": PASSWORD_RESET_PURPOSE,
        }
    )
    uid = urlsafe_base64_encode(force_bytes(account.pk))
    return client.post(
        f"/accounts/password-reset-confirm/{uid}/{token}/",
        {"new_password": NEW, "repeat_password": NEW},
        format="json",
    )


def _change(client, access):
    return client.post(
        "/accounts/change-password/",
        {"current_password": OLD, "new_password": NEW, "repeat_password": NEW},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {access}",
    )


def _invited(organization, inviter):
    """An account that waits for its invitee, with credentials from before."""
    invitee = User.objects.create_user(
        email="invited-cache@example.com",
        password=OLD,
        name="Invited",
        organization=organization,
        invited_by=inviter,
        is_active=False,
    )
    before = _SignedInBefore(invitee)
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=invitee.email,
        invited_by=inviter,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
    )
    return invitee, invite, before


def _accept(client, invitee, invite):
    token = f"offer-{invite_token_generator.for_offer(invite).make_token(invitee)}"
    uid = urlsafe_base64_encode(force_bytes(invitee.pk))
    return client.post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": NEW, "repeat_password": NEW},
        format="json",
    )


causes = pytest.mark.parametrize(
    "cause", [RedisTimeoutError, RedisConnectionError, ResponseError]
)
SIGNUP_MARK = "accounts.views.signup.invalidate_challenges"


@pytest.mark.django_db
class TestAfterTheCommit:
    @causes
    def test_password_reset(self, api_client, user, cause):
        before = _SignedInBefore(user)
        with _cache_goes_away_after_the_mark(SIGNUP_MARK, before, cause) as away:
            response = _reset(api_client, user)
        assert response.status_code == 200, response.content
        _assert_asked_once(away)
        user.refresh_from_db()
        assert user.check_password(NEW)
        _assert_the_old_is_refused(api_client, before)

    @causes
    def test_password_change(self, api_client, user, cause):
        before = _SignedInBefore(user)
        with _cache_goes_away_after_the_mark(SIGNUP_MARK, before, cause) as away:
            response = _change(api_client, before.access)
        assert response.status_code == 200, response.content
        _assert_asked_once(away)
        user.refresh_from_db()
        assert user.check_password(NEW)
        _assert_the_old_is_refused(api_client, before)

    @causes
    def test_accepted_invitation(
        self, api_client, organization, workspace, user, cause
    ):
        invitee, invite, before = _invited(organization, user)
        with _cache_goes_away_after_the_mark(SIGNUP_MARK, before, cause):
            response = _accept(api_client, invitee, invite)
        assert response.status_code == 200, response.content
        invitee.refresh_from_db()
        assert invitee.is_active and invitee.check_password(NEW)
        # The session it answers with is the one that works.
        assert _user_info(api_client, response.json()["access"]).status_code == 200
        _assert_the_old_is_refused(api_client, before)

    @causes
    def test_resent_invitation(
        self, auth_client, api_client, organization, user, cause
    ):
        invitee, _invite, before = _invited(organization, user)
        with (
            patch("accounts.views.workspace_management.email_helper") as mail,
            _cache_goes_away_after_the_mark(
                "accounts.services.two_factor_challenge.invalidate_challenges",
                before,
                cause,
            ),
        ):
            response = auth_client.post(
                "/accounts/user/resend-invite/",
                {"user_id": str(invitee.id)},
                format="json",
            )
        assert response.status_code == 200, response.content
        mail.assert_called_once()
        # Not only refused because the account is still inactive.
        User.objects.filter(pk=invitee.pk).update(is_active=True)
        _assert_the_old_is_refused(api_client, before)


@pytest.mark.django_db(transaction=True)
class TestAfterARealCommit(TestAfterTheCommit):
    """The same with a transaction that ends, so that what waits for the commit runs
    while the cache is away."""


@pytest.mark.django_db
def test_a_saved_change_is_never_called_unsaved(api_client, user):
    with patch(
        "accounts.views.signup.send_password_changed_notice",
        side_effect=_error(RedisTimeoutError),
    ):
        response = _reset(api_client, user)
    assert response.status_code == 500
    assert "not changed" not in response.content.decode()
    user.refresh_from_db()
    assert user.check_password(NEW)


@pytest.mark.django_db
class TestBeforeTheCommit:
    """The mark inside the transaction cannot be written."""

    @contextmanager
    def _no_mark(self):
        with patch(SIGNUP_MARK, side_effect=_error(RedisTimeoutError)) as mark:
            yield
        mark.assert_called_once()

    def test_password_reset(self, api_client, user):
        before = _SignedInBefore(user)
        with self._no_mark():
            response = _reset(api_client, user)
        assert response.status_code == 500
        assert "Your password was not changed." in response.content.decode()
        user.refresh_from_db()
        assert user.check_password(OLD)
        assert _user_info(api_client, before.access).status_code == 200

    def test_password_change(self, api_client, user):
        before = _SignedInBefore(user)
        with self._no_mark():
            response = _change(api_client, before.access)
        assert response.status_code == 500
        assert "Your password was not changed." in response.content.decode()
        user.refresh_from_db()
        assert user.check_password(OLD)
        assert _user_info(api_client, before.access).status_code == 200

    def test_accepted_invitation(self, api_client, organization, workspace, user):
        invitee, invite, _before = _invited(organization, user)
        with self._no_mark():
            response = _accept(api_client, invitee, invite)
        assert response.status_code == 500
        assert "The invitation was not accepted." in response.content.decode()
        invitee.refresh_from_db()
        invite.refresh_from_db()
        assert not invitee.is_active and invitee.check_password(OLD)
        assert invite.status == InviteStatus.PENDING
        # The same link works a few minutes later.
        assert _accept(api_client, invitee, invite).status_code == 200


@pytest.mark.django_db
def test_a_waiting_sign_in_of_the_version_before_goes_on(api_client, user):
    codes = generate_recovery_codes(user)
    waiting = create_challenge(user, ["totp"])
    key = f"2fa_challenge:{waiting}"
    record = json.loads(cache.get(key))
    assert user.password not in json.dumps(record)
    del record["password_digest"]
    cache.set(key, json.dumps(record), timeout=300)
    assert _second_factor(api_client, waiting, codes[0]).status_code == 200


@pytest.mark.unit
@pytest.mark.parametrize(
    "error", [OSError("away"), RedisError("refused"), RedisTimeoutError("silent")]
)
def test_the_first_step_the_cache_fails_is_the_last(error):
    done = []

    def fail():
        raise error

    assert not cache_after_commit("test", fail, lambda: done.append(1))
    assert done == []


@pytest.mark.unit
def test_a_fault_in_our_own_code_is_not_taken_for_a_cache_that_is_away():
    done = []

    def broken():
        raise TypeError("synthetic")

    with pytest.raises(TypeError):
        cache_after_commit("test", broken)
    assert cache_after_commit("test", lambda: done.append(1), lambda: done.append(2))
    assert done == [1, 2]


@pytest.mark.django_db
def test_logout_succeeds_when_redis_is_readonly(api_client, user):
    from redis.exceptions import ReadOnlyError

    tokens = issue_tokens(user, interactive=True)
    with patch(
        "accounts.views.signup.cache.delete",
        side_effect=ReadOnlyError(
            "READONLY You can't write against a read only replica."
        ),
    ):
        response = api_client.post(
            "/accounts/logout/",
            {"refresh_token": tokens["refresh"]},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )

    assert response.status_code == 200, response.content
    assert not AuthToken.objects.filter(user=user, is_active=True).exists()


@pytest.mark.django_db
def test_stale_challenge_does_not_consume_valid_totp_code(api_client, user):
    import pyotp

    from accounts.services.totp_service import confirm_totp_device, create_totp_device

    user.set_password(OLD)
    user.save(update_fields=["password"])
    device, _uri, secret = create_totp_device(user)
    totp = pyotp.TOTP(secret)
    setup_time = timezone.now() - timedelta(seconds=30)
    with patch("accounts.services.totp_service.timezone.now", return_value=setup_time):
        assert confirm_totp_device(user, totp.at(setup_time)) is True
    device.refresh_from_db()
    device.last_used_at = None
    device.save(update_fields=["last_used_at"])

    stale_challenge = create_challenge(user, ["totp"])
    user.set_password(NEW)
    user.save(update_fields=["password"])

    code = totp.now()
    refused = api_client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": stale_challenge, "code": code},
        format="json",
    )
    assert refused.status_code == 400, refused.content
    assert "Credentials changed; sign in again." in refused.content.decode()

    fresh_challenge = create_challenge(user, ["totp"])
    passed = api_client.post(
        "/accounts/2fa/verify/totp/",
        {"challenge_token": fresh_challenge, "code": code},
        format="json",
    )
    assert passed.status_code == 200, passed.content
