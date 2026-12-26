"""Login and password reset answer the same way whatever the account state.

- Login: a wrong password gets the same response (body, headers and cookies)
  for an active account, a deactivated account, an SSO organization's account
  and an address with no account. Each case hashes the password once, and no
  setting is saved before the password is verified.
- Password reset: an account that signs in through SSO gets the same response
  as an address with no account, and no email.
"""

from datetime import datetime
from unittest.mock import ANY, call, patch

import pytest
from django.contrib.auth.hashers import check_password as real_check_password
from django.contrib.auth.hashers import make_password as real_make_password
from django.core.cache import cache
from django.db import OperationalError
from django.test import override_settings
from django.utils import timezone
from psycopg.errors import LockNotAvailable
from rest_framework import status
from temporalio.exceptions import ApplicationError

from accounts.models import User
from accounts.services.auth_security_rate import login_attempt_keys

PASSWORD = "testpassword123"
WRONG_PASSWORD = "not-the-password-1"
UNKNOWN = "uniform-nobody@futureagi.com"
# Response headers that differ per request whatever the account.
PER_REQUEST_HEADERS = {"date", "x-request-id", "traceparent", "server-timing"}


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def deactivated_user(organization, db):
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create_user(
        email="uniform-deactivated@futureagi.com",
        password=PASSWORD,
        name="Deactivated Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )


def _enable_sso(organization, enabled=True):
    from saml2_auth.models import SAMLMetadataModel

    return SAMLMetadataModel.objects.create(
        organization=organization,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"uniform-relay-{organization.id}",
        is_enabled=enabled,
    )


@pytest.fixture
def sso_user(db):
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.roles import OrganizationRoles

    organization = Organization.objects.create(name="Uniform SSO Organization")
    account = User.objects.create_user(
        email="uniform-sso@futureagi.com",
        password=PASSWORD,
        name="SSO Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=account,
        organization=organization,
        defaults={"role": OrganizationRoles.MEMBER, "is_active": True},
    )
    _enable_sso(organization)
    return account


def _login(api_client, email, password, remember_me=False, client_address=None):
    extra = {"REMOTE_ADDR": client_address} if client_address else {}
    return api_client.post(
        "/accounts/token/",
        {"email": email, "password": password, "remember_me": remember_me},
        format="json",
        **extra,
    )


def _observable(response):
    headers = {
        name.lower(): value
        for name, value in response.headers.items()
        if name.lower() not in PER_REQUEST_HEADERS
    }
    cookies = {
        name: {"value": morsel.value, **dict(morsel)}
        for name, morsel in response.cookies.items()
    }
    return response.status_code, response.json(), headers, cookies


def _result(response):
    data = response.json()
    return data.get("result", data)


@pytest.mark.integration
@pytest.mark.api
class TestLoginWrongPassword:
    def test_same_response_for_every_account_state(
        self, api_client, user, deactivated_user, sso_user
    ):
        # One pass with no lockout reset in between; each state comes from its
        # own client address so per-address counting cannot tell them apart.
        observed = {
            state: _observable(
                _login(api_client, email, WRONG_PASSWORD, client_address=address)
            )
            for state, email, address in (
                ("active", user.email, "198.51.100.21"),
                ("deactivated", deactivated_user.email, "198.51.100.22"),
                ("sso", sso_user.email, "198.51.100.23"),
                ("unknown", UNKNOWN, "198.51.100.24"),
            )
        }

        assert len(set(map(repr, observed.values()))) == 1, observed
        status_code, body, _, _ = observed["active"]
        assert status_code == status.HTTP_400_BAD_REQUEST
        assert body["result"]["error_code"] == "LOGIN_INVALID_CREDENTIALS"

    def test_password_is_hashed_once_in_every_account_state(
        self, api_client, user, deactivated_user, sso_user
    ):
        for email in (user.email, deactivated_user.email, sso_user.email, UNKNOWN):
            with (
                patch(
                    "accounts.views.user.check_password",
                    side_effect=real_check_password,
                ) as checked,
                patch(
                    "accounts.views.user.make_password",
                    side_effect=real_make_password,
                ) as hashed,
            ):
                _login(api_client, email, WRONG_PASSWORD)
            calls = checked.call_args_list + hashed.call_args_list
            assert len(calls) == 1, email
            assert calls[0].args[0] == WRONG_PASSWORD

    def test_no_setting_is_saved_before_the_password_is_verified(
        self, api_client, user, deactivated_user
    ):
        for account, password in (
            (user, WRONG_PASSWORD),
            (deactivated_user, WRONG_PASSWORD),
            (deactivated_user, PASSWORD),
        ):
            _login(api_client, account.email, password, remember_me=True)
            account.refresh_from_db()
            assert not (account.config or {}).get("remember_me"), account.email

    def test_settings_are_saved_after_a_verified_password(self, api_client, user):
        _login(api_client, user.email, PASSWORD, remember_me=True)

        user.refresh_from_db()
        assert user.config["remember_me"] is True


@pytest.mark.integration
@pytest.mark.api
class TestLoginDeactivatedAccount:
    def test_reported_only_after_the_correct_password(
        self, api_client, deactivated_user
    ):
        response = _login(api_client, deactivated_user.email, PASSWORD)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _result(response)["error_code"] == "LOGIN_ACCOUNT_DEACTIVATED"

    def test_wrong_password_counts_as_a_failed_attempt(
        self, api_client, deactivated_user
    ):
        email = deactivated_user.email
        address = "198.51.100.22"
        attempts_key, _ = login_attempt_keys(email, address)

        for expected_count in (1, 2):
            response = _login(api_client, email, WRONG_PASSWORD, client_address=address)
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            result = _result(response)
            assert result["error_code"] == "LOGIN_INVALID_CREDENTIALS"
            assert "remaining_attempts" not in result
            assert cache.get(attempts_key) == expected_count


@pytest.fixture
def no_outbound_email():
    with patch("accounts.services.password_reset.email_helper") as mail:
        yield mail


def _reset(api_client, email):
    return api_client.post(
        "/accounts/password-reset-initiate/",
        {"email": email},
        format="json",
    )


def _assert_reset_link_issued(response, mail, oss, link_in_response):
    assert response.status_code == status.HTTP_200_OK, response.content
    if oss and link_in_response:
        # The self-hosted opt-in hands the link over in the response instead.
        assert "reset_link" in response.json()["result"]
        mail.assert_not_called()
    else:
        mail.assert_called_once()


def _reset_modes(oss, link_in_response):
    return (
        patch("accounts.views.signup.is_oss", return_value=oss),
        patch(
            "accounts.views.signup.oss_reset_link_in_response",
            return_value=link_in_response,
        ),
        patch("accounts.views.signup.email_delivery_configured", return_value=True),
    )


def _mail_attempt(attempt, email, requested_at):
    """Run the reset mail activity as the worker runs that attempt of it."""
    from dataclasses import replace

    from temporalio.testing import ActivityEnvironment

    from accounts.services.password_reset import send_password_reset_email

    environment = ActivityEnvironment()
    environment.info = replace(environment.info, attempt=attempt)
    return environment.run(send_password_reset_email.run_sync, email, requested_at)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_cloud_reset_enqueues_before_checking_the_account(
    api_client, user, deactivated_user, sso_user, mailoutbox
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services.password_reset import send_password_reset_email
    from analytics.utils import MixpanelEvents, get_mixpanel_properties

    addresses = [
        user.email.upper(),
        UNKNOWN,
        sso_user.email,
        deactivated_user.email,
        user.email,
    ]
    rows = AuthToken.objects.filter(
        auth_origin=PASSWORD_RESET_ORIGIN, user__in=[user, sso_user, deactivated_user]
    )
    before = timezone.now()
    with (
        override_settings(PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS=0),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch.object(send_password_reset_email, "apply_async") as enqueue,
        CaptureQueriesContext(connection) as queries,
    ):
        responses = [_reset(api_client, address) for address in addresses]
    after = timezone.now()

    assert all(response.status_code == 200 for response in responses)
    assert all(response.content == responses[0].content for response in responses)
    assert set(responses[0].json()["result"]) == {"message"}
    # Each job carries the entered address and the time of its own request.
    assert enqueue.call_args_list == [
        call(args=(address, ANY), dispatch_timeout_seconds=5) for address in addresses
    ]
    jobs = [job.kwargs["args"] for job in enqueue.call_args_list]
    times = [datetime.fromisoformat(requested_at) for _, requested_at in jobs]
    assert before <= times[0] and times == sorted(times) and times[-1] <= after
    assert not any(f'"{User._meta.db_table}"' in q["sql"] for q in queries)
    assert not rows.exists()
    assert not mailoutbox

    # Process the actual queued inputs. Only the password account gets a row
    # and mail. Its second request came before that row was minted, so the
    # same link answers it: no second row and no second mail.
    properties = get_mixpanel_properties(user=user)
    assert properties["email"] == user.email
    with patch("accounts.services.password_reset.track_mixpanel_event") as track:
        for job in jobs:
            send_password_reset_email.run_sync(*job)
        first = rows.get()
        assert first.user_id == user.pk and first.is_active
        assert [message.to for message in mailoutbox] == [[user.email]]

        # A request made after that link exists replaces rather than reuses it.
        with (
            patch("accounts.views.signup.is_oss", return_value=False),
            patch.object(send_password_reset_email, "apply_async") as later,
        ):
            assert _reset(api_client, user.email).status_code == 200
        send_password_reset_email.run_sync(*later.call_args.kwargs["args"])

    # One event for each request of the password account.
    event = call(MixpanelEvents.RESET_PASS.value, properties)
    assert track.call_args_list == [event, event, event]
    first.refresh_from_db()
    assert not first.is_active
    assert rows.get(is_active=True).user_id == user.pk
    assert [message.to for message in mailoutbox] == [[user.email], [user.email]]


def _account_spelled(email, organization, is_active=True):
    """An account stored with this exact spelling, as older accounts can be."""
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create(
        email=email,
        name="Spelled Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=is_active,
    )


def _live_reset_accounts():
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken

    return set(
        AuthToken.objects.filter(
            auth_origin=PASSWORD_RESET_ORIGIN, is_active=True
        ).values_list("user_id", flat=True)
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
class TestPasswordResetLetterCase:
    """The entered address resolves as at sign-in; the mail goes to the stored one."""

    @pytest.fixture(autouse=True)
    def _cloud_with_mail(self, settings):
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        # Every spelling of an address shares one cooldown.
        settings.PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS = 0
        with patch("accounts.views.signup.is_oss", return_value=False):
            yield

    @pytest.mark.parametrize(
        "entered",
        ["Reader@example.com", "reader@example.com", "READER@EXAMPLE.COM"],
    )
    def test_an_account_stored_with_capitals_gets_its_link(
        self, api_client, organization, mailoutbox, entered
    ):
        account = _account_spelled("Reader@example.com", organization)

        known = _reset(api_client, entered)
        unknown = _reset(api_client, UNKNOWN)

        assert known.status_code == unknown.status_code == status.HTTP_200_OK
        assert known.content == unknown.content
        assert [message.to for message in mailoutbox] == [["Reader@example.com"]]
        assert _live_reset_accounts() == {account.pk}

    def test_accounts_that_differ_only_in_case_each_get_their_own_link(
        self, api_client, organization, mailoutbox
    ):
        capitals = _account_spelled("Reader@example.com", organization)
        lowered = _account_spelled("reader@example.com", organization)

        assert _reset(api_client, capitals.email).status_code == status.HTTP_200_OK
        assert [message.to for message in mailoutbox] == [[capitals.email]]
        assert _live_reset_accounts() == {capitals.pk}

        assert _reset(api_client, lowered.email).status_code == status.HTTP_200_OK
        assert [message.to for message in mailoutbox] == [
            [capitals.email],
            [lowered.email],
        ]
        assert _live_reset_accounts() == {capitals.pk, lowered.pk}

    def test_a_spelling_that_fits_two_accounts_sends_nothing(
        self, api_client, organization, mailoutbox
    ):
        _account_spelled("Reader@example.com", organization)
        _account_spelled("READER@example.com", organization)

        ambiguous = _reset(api_client, "reader@example.com")
        unknown = _reset(api_client, UNKNOWN)

        assert ambiguous.status_code == unknown.status_code == status.HTTP_200_OK
        assert ambiguous.content == unknown.content
        assert not mailoutbox
        assert not _live_reset_accounts()

    def test_a_deactivated_account_stored_with_capitals_gets_no_mail(
        self, api_client, organization, mailoutbox
    ):
        _account_spelled("Reader@example.com", organization, is_active=False)

        deactivated = _reset(api_client, "reader@example.com")
        unknown = _reset(api_client, UNKNOWN)

        assert deactivated.status_code == unknown.status_code == status.HTTP_200_OK
        assert deactivated.content == unknown.content
        assert not mailoutbox
        assert not _live_reset_accounts()

    def test_the_self_hosted_link_is_for_the_account_with_that_spelling(
        self, api_client, organization, mailoutbox
    ):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        capitals = _account_spelled("Reader@example.com", organization)
        _account_spelled("reader@example.com", organization)

        mode, link, delivery = _reset_modes(oss=True, link_in_response=True)
        with mode, link, delivery:
            response = _reset(api_client, capitals.email)

        assert response.status_code == status.HTTP_200_OK, response.content
        uid = urlsafe_base64_encode(force_bytes(capitals.pk))
        assert f"/{uid}/" in response.json()["result"]["reset_link"]
        assert _live_reset_accounts() == {capitals.pk}
        assert not mailoutbox


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_reset_mail_retry_replaces_the_failed_link(user, settings, mailoutbox):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services import password_reset
    from analytics.utils import MixpanelEvents

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    requested_at = timezone.now().isoformat()
    # Every row, including a link withdrawn after its email failed.
    rows = AuthToken.all_objects.filter(user=user, auth_origin=PASSWORD_RESET_ORIGIN)
    rejected = OSError(user.email)
    with (
        patch.object(password_reset, "track_mixpanel_event") as track,
        patch.object(password_reset, "logger") as log,
    ):
        with (
            patch.object(password_reset, "email_helper", side_effect=rejected),
            pytest.raises(RuntimeError) as error,
        ):
            _mail_attempt(1, user.email, requested_at)
        assert str(error.value) == "Password reset email processing failed."
        assert error.value.__cause__ is None and error.value.__suppress_context__
        log.warning.assert_called_once_with(
            "password_reset_email_failed", reason="mail_provider"
        )
        first = rows.get()
        assert not first.is_active and first.deleted
        assert not mailoutbox

        # The same request's next attempt uses the real mail helper and the
        # in-memory backend.
        _mail_attempt(2, user.email, requested_at)

    assert rows.count() == 2
    assert rows.get(is_active=True).pk != first.pk
    assert [message.to for message in mailoutbox] == [[user.email]]
    # One product event for the one request, not one per attempt.
    track.assert_called_once()
    assert track.call_args.args[0] == MixpanelEvents.RESET_PASS.value


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_a_delayed_retry_keeps_a_later_delivered_link(user, settings, mailoutbox):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services import password_reset

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    rows = AuthToken.all_objects.filter(user=user, auth_origin=PASSWORD_RESET_ORIGIN)
    first_request = timezone.now().isoformat()
    with patch.object(password_reset, "track_mixpanel_event") as track:
        with (
            patch.object(password_reset, "email_helper", side_effect=OSError()),
            pytest.raises(password_reset.PasswordResetUnavailable),
        ):
            _mail_attempt(1, user.email, first_request)

        # A second request is made and its link is delivered.
        _mail_attempt(1, user.email, timezone.now().isoformat())
        delivered = rows.get(is_active=True)
        assert [message.to for message in mailoutbox] == [[user.email]]

        # The first request's retry runs only after that.
        _mail_attempt(2, user.email, first_request)

    delivered.refresh_from_db()
    assert delivered.is_active
    # The withdrawn first link and the delivered one; the retry minted nothing.
    assert rows.count() == 2
    assert [message.to for message in mailoutbox] == [[user.email]]
    assert track.call_count == 2


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_a_link_that_cannot_be_withdrawn_fails_with_the_fixed_message(user, settings):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services import password_reset

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    rows = AuthToken.all_objects.filter(user=user, auth_origin=PASSWORD_RESET_ORIGIN)
    filter_rows = AuthToken.objects.filter

    def unwritable(*args, **kwargs):
        # Only the withdrawal names a single row.
        if "pk" in kwargs:
            raise OperationalError(user.email)
        return filter_rows(*args, **kwargs)

    with (
        patch.object(password_reset, "track_mixpanel_event"),
        patch.object(password_reset, "logger") as log,
        patch.object(password_reset, "email_helper", side_effect=OSError(user.email)),
        patch.object(AuthToken.objects, "filter", side_effect=unwritable),
        pytest.raises(RuntimeError) as raised,
    ):
        _mail_attempt(1, user.email, timezone.now().isoformat())

    assert str(raised.value) == "Password reset email processing failed."
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert log.warning.call_args_list == [
        call("password_reset_email_failed", reason="mail_provider"),
        call("password_reset_email_failed", reason="database"),
    ]
    assert rows.get().is_active


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_reset_mail_retry_sends_after_attempt_one_dies_after_commit(
    user, settings, mailoutbox
):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services import password_reset
    from analytics.utils import MixpanelEvents

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    requested_at = timezone.now().isoformat()
    rows = AuthToken.all_objects.filter(user=user, auth_origin=PASSWORD_RESET_ORIGIN)
    with patch.object(password_reset, "track_mixpanel_event") as track:
        # Simulate worker death after issue_password_reset commits so _withdraw never runs.
        with (
            patch.object(password_reset, "email_helper", side_effect=SystemExit(1)),
            pytest.raises(SystemExit),
        ):
            _mail_attempt(1, user.email, requested_at)

        first = rows.get()
        assert first.is_active and not first.deleted
        assert not mailoutbox

        # The retry must not treat attempt 1's undelivered row as already answered.
        _mail_attempt(2, user.email, requested_at)

    first.refresh_from_db()
    assert not first.is_active
    assert rows.count() == 2
    delivered = rows.get(is_active=True)
    assert delivered.pk != first.pk
    assert delivered.last_used_at is not None
    assert [message.to for message in mailoutbox] == [[user.email]]
    track.assert_called_once()
    assert track.call_args.args[0] == MixpanelEvents.RESET_PASS.value


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_reset_mail_retry_sends_after_failed_withdrawal(user, settings, mailoutbox):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services import password_reset

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    requested_at = timezone.now().isoformat()
    rows = AuthToken.all_objects.filter(user=user, auth_origin=PASSWORD_RESET_ORIGIN)
    filter_rows = AuthToken.objects.filter

    def unwritable(*args, **kwargs):
        if "pk" in kwargs:
            raise OperationalError(user.email)
        return filter_rows(*args, **kwargs)

    with patch.object(password_reset, "track_mixpanel_event"):
        with (
            patch.object(
                password_reset, "email_helper", side_effect=OSError(user.email)
            ),
            patch.object(AuthToken.objects, "filter", side_effect=unwritable),
            pytest.raises(password_reset.PasswordResetUnavailable),
        ):
            _mail_attempt(1, user.email, requested_at)

        first = rows.get()
        assert first.is_active and not first.deleted
        assert not mailoutbox

        _mail_attempt(2, user.email, requested_at)

    first.refresh_from_db()
    assert not first.is_active
    assert rows.count() == 2
    assert rows.get(is_active=True).pk != first.pk
    assert [message.to for message in mailoutbox] == [[user.email]]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_issue_password_reset_locks_account_with_for_no_key_update(user):
    import threading

    from django.db import connection, connections, transaction
    from django.test.utils import CaptureQueriesContext

    from accounts.services import password_reset

    with (
        patch.object(password_reset, "track_mixpanel_event"),
        CaptureQueriesContext(connection) as queries,
    ):
        issued = password_reset.issue_password_reset(user.email)

    assert issued is not None
    sqls = [q["sql"] for q in queries.captured_queries]
    lock_idx = next(
        (
            i
            for i, sql in enumerate(sqls)
            if "FOR NO KEY UPDATE" in sql.upper() and "accounts_user" in sql.lower()
        ),
        None,
    )
    token_idx = next(
        (i for i, sql in enumerate(sqls) if "accounts_auth_token" in sql.lower()),
        None,
    )
    assert lock_idx is not None
    assert token_idx is not None and lock_idx < token_idx

    # Prove runtime serialization: a concurrent holder of the user row lock
    # blocks issue_password_reset until the holder commits.
    lock_held = threading.Event()
    release_lock = threading.Event()
    issued_done = threading.Event()
    results = []
    errors = []

    def hold_account_lock():
        try:
            with transaction.atomic():
                User.objects.select_for_update(no_key=True).get(pk=user.pk)
                lock_held.set()
                release_lock.wait(timeout=5)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            connections.close_all()

    def run_issue():
        try:
            with patch.object(password_reset, "track_mixpanel_event"):
                results.append(password_reset.issue_password_reset(user.email))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            issued_done.set()
            connections.close_all()

    holder = threading.Thread(target=hold_account_lock)
    issuer = threading.Thread(target=run_issue)
    holder.start()
    assert lock_held.wait(timeout=5)
    issuer.start()
    try:
        assert not issued_done.wait(timeout=0.25)
    finally:
        release_lock.set()
        holder.join(timeout=5)
        issuer.join(timeout=5)

    assert not errors
    assert issued_done.is_set()
    assert len(results) == 1 and results[0] is not None


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("failure", "reason"),
    [(OperationalError, "database"), (OperationalError, "lock"), (ValueError, "other")],
)
def test_reset_issuance_logs_only_the_failure_category(user, settings, failure, reason):
    from accounts.services import password_reset

    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    error = failure(user.email)
    if reason == "lock":
        error.__cause__ = LockNotAvailable(user.email)
    requested_at = timezone.now().isoformat()
    with (
        patch.object(password_reset, "retire_password_reset_links", side_effect=error),
        patch.object(password_reset, "logger") as log,
        pytest.raises(RuntimeError) as raised,
    ):
        password_reset.send_password_reset_email.run_sync(user.email, requested_at)

    assert str(raised.value) == "Password reset email processing failed."
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    log.warning.assert_called_once_with("password_reset_email_failed", reason=reason)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_reset_mail_without_delivery_is_not_retried(user, settings, mailoutbox):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services import password_reset

    settings.EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
    requested_at = timezone.now().isoformat()
    with (
        patch.object(password_reset, "logger") as log,
        pytest.raises(ApplicationError) as error,
    ):
        password_reset.send_password_reset_email.run_sync(user.email, requested_at)

    assert error.value.non_retryable
    log.warning.assert_called_once_with(
        "password_reset_email_failed", reason="mail_provider"
    )
    assert not AuthToken.objects.filter(
        user=user, auth_origin=PASSWORD_RESET_ORIGIN
    ).exists()
    assert not mailoutbox


@pytest.mark.integration
@pytest.mark.api
def test_cloud_reset_dispatch_failure_does_not_fall_back_to_sending(
    api_client, user, mailoutbox
):
    from accounts.models.auth_token import PASSWORD_RESET_ORIGIN, AuthToken
    from accounts.services.password_reset import send_password_reset_email

    with (
        patch("accounts.views.signup.is_oss", return_value=False),
        patch.object(
            send_password_reset_email, "apply_async", side_effect=OSError(UNKNOWN)
        ),
        patch("accounts.services.password_reset.logger") as log,
    ):
        known = _reset(api_client, user.email)
        unknown = _reset(api_client, UNKNOWN)

    assert known.status_code == unknown.status_code == 503
    assert known.content == unknown.content
    assert UNKNOWN.encode() not in unknown.content
    warning = call("password_reset_dispatch_failed", reason="other")
    assert log.warning.call_args_list == [warning, warning]
    assert not mailoutbox
    assert not AuthToken.objects.filter(
        user=user, auth_origin=PASSWORD_RESET_ORIGIN
    ).exists()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.usefixtures("deliver_reset_mail_inline")
@pytest.mark.parametrize(
    "oss,link_in_response", [(False, False), (True, False), (True, True)]
)
class TestPasswordResetForSsoAccount:
    def test_same_response_as_an_address_with_no_account(
        self, api_client, sso_user, no_outbound_email, oss, link_in_response
    ):
        from accounts.models.auth_token import AuthToken

        tokens_before = AuthToken.objects.filter(user=sso_user).count()
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            sso = _reset(api_client, sso_user.email)
            nobody = _reset(api_client, UNKNOWN)

        assert sso.status_code == nobody.status_code
        # The self-hosted messages name the entered address; the cloud
        # response is identical even before this substitution.
        assert str(sso.json()).replace(sso_user.email, "<address>") == str(
            nobody.json()
        ).replace(UNKNOWN, "<address>")
        no_outbound_email.assert_not_called()
        assert AuthToken.objects.filter(user=sso_user).count() == tokens_before

    def test_disabled_sso_still_gets_a_reset_email(
        self, api_client, user, no_outbound_email, oss, link_in_response
    ):
        _enable_sso(user.organization, enabled=False)
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            response = _reset(api_client, user.email)

        _assert_reset_link_issued(response, no_outbound_email, oss, link_in_response)

    def test_active_user_who_left_an_sso_organization_still_gets_a_reset_email(
        self, api_client, user, sso_user, no_outbound_email, oss, link_in_response
    ):
        from accounts.models.organization_membership import OrganizationMembership

        # The account still points at the SSO organization it left; its live
        # membership is elsewhere.
        OrganizationMembership.no_workspace_objects.create(
            user=user, organization=sso_user.organization, is_active=False
        )
        user.organization = sso_user.organization
        user.save(update_fields=["organization"])
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            response = _reset(api_client, user.email)

        _assert_reset_link_issued(response, no_outbound_email, oss, link_in_response)

    def test_sso_through_any_live_membership_gets_the_unknown_address_response(
        self, api_client, user, sso_user, no_outbound_email, oss, link_in_response
    ):
        from accounts.models.auth_token import AuthToken
        from accounts.models.organization import Organization
        from accounts.models.organization_membership import OrganizationMembership

        # Primary organization with a disabled IdP, live memberships in two
        # organizations with enabled IdPs: SSO login has no single choice, but
        # the account still signs in through SSO.
        _enable_sso(user.organization, enabled=False)
        for name in ("Uniform SSO Second", "Uniform SSO Third"):
            organization = Organization.objects.create(name=name)
            _enable_sso(organization)
            OrganizationMembership.no_workspace_objects.create(
                user=user, organization=organization, is_active=True
            )
        tokens_before = AuthToken.objects.filter(user=user).count()
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            member = _reset(api_client, user.email)
            nobody = _reset(api_client, UNKNOWN)

        assert member.status_code == nobody.status_code
        assert str(member.json()).replace(user.email, "<address>") == str(
            nobody.json()
        ).replace(UNKNOWN, "<address>")
        no_outbound_email.assert_not_called()
        assert AuthToken.objects.filter(user=user).count() == tokens_before

    def test_deactivated_account_gets_the_unknown_address_response(
        self, api_client, user, no_outbound_email, oss, link_in_response
    ):
        from accounts.models.auth_token import AuthToken

        user.is_active = False
        user.save(update_fields=["is_active"])
        tokens_before = AuthToken.objects.filter(user=user).count()
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            member = _reset(api_client, user.email)
            nobody = _reset(api_client, UNKNOWN)

        assert member.status_code == nobody.status_code
        assert str(member.json()).replace(user.email, "<address>") == str(
            nobody.json()
        ).replace(UNKNOWN, "<address>")
        no_outbound_email.assert_not_called()
        assert AuthToken.objects.filter(user=user).count() == tokens_before

    def test_account_deactivated_by_a_row_update_gets_the_unknown_address_response(
        self, api_client, user, no_outbound_email, oss, link_in_response
    ):
        from accounts.models.auth_token import AuthToken

        # A direct row update skips save() and every model signal.
        User.objects.filter(pk=user.pk).update(is_active=False)
        tokens_before = AuthToken.objects.filter(user=user).count()
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            member = _reset(api_client, user.email)
            nobody = _reset(api_client, UNKNOWN)

        assert member.status_code == nobody.status_code
        assert str(member.json()).replace(user.email, "<address>") == str(
            nobody.json()
        ).replace(UNKNOWN, "<address>")
        no_outbound_email.assert_not_called()
        assert AuthToken.objects.filter(user=user).count() == tokens_before

    def test_account_without_sso_still_gets_a_reset_email(
        self, api_client, user, no_outbound_email, oss, link_in_response
    ):
        mode, link, delivery = _reset_modes(oss, link_in_response)
        with mode, link, delivery:
            response = _reset(api_client, user.email)

        _assert_reset_link_issued(response, no_outbound_email, oss, link_in_response)


@pytest.mark.integration
@pytest.mark.api
def test_confirming_a_reset_never_reactivates_an_account(api_client, user):
    from django.contrib.auth.hashers import check_password
    from django.utils import timezone
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import (
        PASSWORD_RESET_PURPOSE,
        AuthToken,
        AuthTokenType,
    )

    # A reset link issued before an admin deactivated the account.
    access = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message(
        {
            "user_id": str(user.id),
            "id": str(access.id),
            "purpose": PASSWORD_RESET_PURPOSE,
        }
    )
    user.is_active = False
    user.save(update_fields=["is_active"])
    new_password = "Another-Pass-9341!"

    response = api_client.post(
        f"/accounts/password-reset-confirm/{urlsafe_base64_encode(force_bytes(user.pk))}/{token}/",
        {"new_password": new_password, "repeat_password": new_password},
        format="json",
    )

    user.refresh_from_db()
    assert user.is_active is False, response.content
    if response.status_code == status.HTTP_200_OK:
        assert check_password(new_password, user.password)


@pytest.mark.integration
@pytest.mark.api
def test_reset_link_after_a_row_update_deactivation_is_spent_unused(api_client, user):
    from django.utils import timezone
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import (
        PASSWORD_RESET_PURPOSE,
        AuthToken,
        AuthTokenType,
    )

    # A reset link issued before the account was turned off with a direct row
    # update, which skips save() and every model signal.
    access = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message(
        {
            "user_id": str(user.id),
            "id": str(access.id),
            "purpose": PASSWORD_RESET_PURPOSE,
        }
    )
    User.objects.filter(pk=user.pk).update(is_active=False)
    password = User.objects.get(pk=user.pk).password
    new_password = "Another-Pass-5517!"
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

    response = api_client.post(
        f"/accounts/password-reset-confirm/{uidb64}/{token}/",
        {"new_password": new_password, "repeat_password": new_password},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    user.refresh_from_db()
    assert user.is_active is False
    assert user.password == password
    access.refresh_from_db()
    assert access.is_active is False
