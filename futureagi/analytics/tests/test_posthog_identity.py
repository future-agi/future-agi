from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.cache import caches
from django.http import HttpResponse
from django.urls import resolve
from posthog import Posthog

from analytics.posthog_util import posthog_tracker
from analytics.tests.fixtures import _posthog_legacy_snapshot  # noqa: F401
from tfc.middleware.posthog_middleware import PostHogMiddleware
from tfc.settings.settings import default_error_next_url


@pytest.fixture
def client_spy():
    with patch.object(posthog_tracker, "client") as client:
        yield client


@pytest.fixture
def user():
    return SimpleNamespace(
        id=uuid4(),
        email="user@example.com",
        name="Example",
        is_authenticated=True,
        organization_id=uuid4(),
        default_workspace_id=uuid4(),
    )


def test_profile_uses_the_app_user_id_and_aliases_email_once(
    user, posthog_legacy_snapshot
):
    posthog_legacy_snapshot(user)
    events = []

    def record(event):
        events.append(event)
        return event

    sdk = Posthog("test", send=False, before_send=record)
    with patch.object(posthog_tracker, "client", sdk):
        assert posthog_tracker.identify_user(user)
        user.name = "Updated"
        assert posthog_tracker.identify_user(user)

    # The browser has already identified this UUID. It must be the original
    # person on the wire, not the alias PostHog would try to merge into it.
    assert [event["event"] for event in events] == ["$create_alias", "$set", "$set"]
    alias, first, updated = events
    assert alias["distinct_id"] == alias["properties"]["distinct_id"] == str(user.id)
    assert alias["properties"]["alias"] == user.email
    assert first["distinct_id"] == updated["distinct_id"] == str(user.id)
    assert first["$set"] == {"email": user.email, "name": "Example"}
    assert updated["$set"] == {"email": user.email, "name": "Updated"}


@pytest.mark.parametrize("history", ["after_cutover", "no_email"])
def test_only_accounts_that_predate_the_cutover_are_aliased(
    client_spy, user, posthog_legacy_snapshot, history
):
    if history == "after_cutover":
        # A newer account reusing a freed email must not inherit its history.
        posthog_legacy_snapshot()
        user.created_at = datetime.now(UTC)
    else:
        posthog_legacy_snapshot(user)
        user.email = ""

    assert posthog_tracker.identify_user(user)
    client_spy.alias.assert_not_called()
    client_spy.set.assert_called_once_with(
        distinct_id=str(user.id), properties={"email": user.email, "name": user.name}
    )


def test_alias_failure_allows_retry_and_still_updates_profile(
    client_spy, user, posthog_legacy_snapshot
):
    posthog_legacy_snapshot(user)
    client_spy.alias.side_effect = [RuntimeError("tracker unavailable"), str(uuid4())]

    assert not posthog_tracker.identify_user(user)
    client_spy.set.assert_called_once()
    assert posthog_tracker.identify_user(user)
    assert client_spy.alias.call_count == 2


def test_alias_completion_follows_enqueue_under_a_bounded_redis_lock(
    client_spy, user, posthog_legacy_snapshot
):
    posthog_legacy_snapshot(user)
    backend = caches["default"]
    done = f"posthog:email-alias:{user.id}"

    def enqueue(**kwargs):
        assert backend.get(done) is None
        return "queued-alias"

    client_spy.alias.side_effect = enqueue
    with patch.object(backend, "lock", create=True) as make_lock:
        lock = make_lock.return_value
        lock.acquire.return_value = False
        assert posthog_tracker.alias_legacy_email(user)
        client_spy.alias.assert_not_called()
        assert backend.get(done) is None
        lock.release.assert_not_called()

        lock.acquire.return_value = True
        assert posthog_tracker.alias_legacy_email(user)
        make_lock.assert_called_with(f"{done}:pending", timeout=60)
        lock.acquire.assert_called_with(blocking=False)
        client_spy.alias.assert_called_once()
        assert backend.get(done)
        lock.release.assert_called_once()


def test_profile_without_email_does_not_send_an_alias(client_spy, user):
    user.email = ""
    posthog_tracker.identify_user(user)

    client_spy.alias.assert_not_called()
    client_spy.set.assert_called_once_with(
        distinct_id=str(user.id), properties={"email": "", "name": user.name}
    )


def test_request_uses_the_app_user_id_and_keeps_groups(client_spy, rf, user):
    request = rf.get("/accounts/user-info/")
    request.user = user
    request.resolver_match = resolve(request.path)
    middleware = PostHogMiddleware(lambda _: HttpResponse(status=403))
    with patch("tfc.deployment_telemetry.events.record_request_event"):
        assert middleware(request).status_code == 403

    client_spy.capture.assert_called_once()
    args, kwargs = client_spy.capture.call_args
    assert args == ("api_request",)
    assert kwargs["distinct_id"] == str(user.id)
    assert kwargs["properties"]["status_code"] == 403
    assert kwargs["groups"] == {
        "organization": str(user.organization_id),
        "workspace": str(user.default_workspace_id),
    }


@pytest.mark.parametrize(
    ("path", "status", "redirect", "error_code"),
    [
        ("/accounts/signup/", 201, "", None),
        ("/accounts/token/", 401, "", "auth_request_failed"),
        ("/accounts/activate/uid/link/", 400, "", "auth_request_failed"),
        ("/saml2_auth/github/callback/", 302, "?sso_token=test", None),
        (
            "/saml2_auth/auth/callback/",
            302,
            f"{default_error_next_url}&reason=detail",
            "auth_denied",
        ),
    ],
)
def test_anonymous_auth_outcomes_only_send_template_status_and_code(
    client_spy, rf, path, status, redirect, error_code
):
    request = rf.get(path, {"code": "query-value"})
    request.user = AnonymousUser()
    request.resolver_match = resolve(path)
    response = HttpResponse("response detail", status=status)
    if redirect:
        response["Location"] = redirect

    middleware = PostHogMiddleware(lambda _: response)
    middleware._capture_api_event(request, response, 1)

    client_spy.capture.assert_called_once_with(
        "api_request",
        properties={
            "path": f"/{request.resolver_match.route}",
            "status_code": status,
            "error_code": error_code,
        },
        groups={},
    )


@pytest.mark.parametrize("route", ["password-reset-confirm", "accept-invitation"])
def test_link_outcomes_do_not_send_raw_paths(client_spy, rf, user, route):
    path = f"/accounts/{route}/uid/link/"
    request = rf.get(path)
    request.user = user
    response = HttpResponse(status=403)
    middleware = PostHogMiddleware(lambda _: response)

    request.resolver_match = resolve(path)
    middleware._capture_api_event(request, response, 1)
    assert client_spy.capture.call_args.kwargs["properties"] == {
        "path": f"/accounts/{route}/<uidb64>/<token>/",
        "status_code": 403,
        "error_code": "auth_request_failed",
    }

    request.resolver_match = None
    middleware._capture_api_event(request, response, 1)
    assert client_spy.capture.call_args.kwargs["properties"]["path"] == "unresolved"


def test_anonymous_capture_requires_a_resolved_auth_view(client_spy, rf):
    response = HttpResponse(status=403)
    middleware = PostHogMiddleware(lambda _: response)
    for path, matched in (
        ("/accounts/token/missing/", False),
        ("/accounts/user-info/", True),
        ("/accounts/token/", True),
    ):
        request = rf.get(path)
        request.user = AnonymousUser()
        request.resolver_match = resolve(path) if matched else None
        middleware._capture_api_event(request, response, 1)

    client_spy.capture.assert_called_once()
    properties = client_spy.capture.call_args.kwargs["properties"]
    assert properties["path"] == "/accounts/token/"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("2026-11-30T12:00:00Z", datetime(2026, 11, 30, 12, tzinfo=UTC)),
        (" 2026-11-30T12:00:00 \n", datetime(2026, 11, 30, 12, tzinfo=UTC)),
        ("2026-11-30T17:30:00+05:30", datetime(2026, 11, 30, 12, tzinfo=UTC)),
        ("not-a-date", None),
    ],
)
def test_cutover_is_parsed_and_an_invalid_value_disables_aliasing(
    monkeypatch, raw, expected
):
    from analytics.posthog_util import _email_alias_cutover

    if raw is None:
        monkeypatch.delenv("POSTHOG_EMAIL_ALIAS_CUTOVER", raising=False)
    else:
        monkeypatch.setenv("POSTHOG_EMAIL_ALIAS_CUTOVER", raw)
    assert _email_alias_cutover() == expected


@pytest.mark.parametrize("case", ["no_created_at", "at_cutover", "invalid_cutover"])
def test_no_alias_without_a_created_at_before_a_valid_cutover(
    client_spy, user, monkeypatch, case
):
    cutover = datetime(2026, 11, 30, 12, tzinfo=UTC)
    monkeypatch.setenv("POSTHOG_EMAIL_ALIAS_CUTOVER", cutover.isoformat())
    if case == "no_created_at":
        user.created_at = None
    elif case == "at_cutover":
        user.created_at = cutover
    else:
        user.created_at = cutover - timedelta(days=1)
        monkeypatch.setenv("POSTHOG_EMAIL_ALIAS_CUTOVER", "not-a-date")

    assert posthog_tracker.identify_user(user)
    client_spy.alias.assert_not_called()
    client_spy.set.assert_called_once()


def test_no_alias_while_the_cutover_is_unset(client_spy, user, monkeypatch):
    # Until a deployment records when it switched to UUID identities, no account
    # can be told apart from one that reuses a deleted owner's email.
    monkeypatch.delenv("POSTHOG_EMAIL_ALIAS_CUTOVER", raising=False)
    user.created_at = datetime(2020, 1, 1, tzinfo=UTC)

    with patch("analytics.posthog_util.logger") as log:
        assert posthog_tracker.identify_user(user)
    client_spy.alias.assert_not_called()
    client_spy.set.assert_called_once()
    log.warning.assert_not_called()
