"""The SSO step-up state is bound to the browser that started it.

The start sets a random binding in an HttpOnly, Secure, SameSite=Lax cookie scoped to the
callback path, and keeps only its hash on the state row. The callback consumes the state, in the
same locked transaction, only for the browser that presents the matching binding. A mismatch
or an absent binding is refused and the state is consumed, so a stolen redirect cannot be retried
or probed. The nonce's single use, expiry, purge and the auth_time floor are unchanged.
"""

import time

import pytest
from django.urls import reverse

from accounts.models.sso_step_up_state import SsoStepUpState
from accounts.tests import test_sso_step_up as _test_sso_step_up
from accounts.tests.test_omega_auth_time import _access, _reload
from accounts.tests.test_sso_step_up import (  # noqa: F401  (fixtures and helpers)
    BINDING_COOKIE,
    _callback,
    _ok,
    _start,
    _state_of,
    signing_keys,
)

# Shared fixtures, bound by name so pytest finds them in this module.
identity_server = _test_sso_step_up.identity_server
sso_user = _test_sso_step_up.sso_user

pytestmark = pytest.mark.django_db


def _started(bearer):
    response = _start(bearer)
    state = _state_of(response)[1]["state"][0]
    return state, response


def test_the_start_sets_a_scoped_httponly_samesite_binding_cookie(sso_user):
    _, bearer = _access(sso_user)
    _, response = _started(bearer)
    morsel = response.cookies[BINDING_COOKIE]
    assert morsel.value and len(morsel.value) >= 32
    assert morsel["httponly"] and morsel["secure"]
    assert morsel["samesite"] == "Lax"
    assert morsel["path"] == reverse("auth0_callback")
    assert 0 < int(morsel["max-age"]) <= 900
    assert response["Cache-Control"] == "no-store"


def test_only_a_hash_of_the_binding_is_stored(sso_user):
    _, bearer = _access(sso_user)
    _, response = _started(bearer)
    value = response.cookies[BINDING_COOKIE].value
    (row,) = SsoStepUpState.objects.all()
    stored = [str(getattr(row, f.name)) for f in SsoStepUpState._meta.fields]
    assert value not in " ".join(stored)
    assert row.binding_hash and row.binding_hash != value


def test_a_callback_in_another_browser_with_the_same_sid_is_refused(
    identity_server, sso_user
):
    mine, bearer = _access(sso_user)
    state, _ = _started(bearer)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    # Browser B holds the redirect URL (and the same sid) but not the binding.
    assert _ok(_callback(state, binding=None)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None
    # The state was consumed by the refusal: the real browser cannot retry it either.
    assert not SsoStepUpState.objects.exists()
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_a_callback_with_a_wrong_binding_is_refused(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state, _ = _started(bearer)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state, binding="x" * 43)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None
    assert not SsoStepUpState.objects.exists()


def test_a_binding_from_another_start_is_refused(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    first, first_response = _started(bearer)
    second, _ = _started(bearer)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    other = first_response.cookies[BINDING_COOKIE].value
    assert _ok(_callback(second, binding=other)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_the_matching_browser_succeeds_exactly_once_and_the_cookie_is_cleared(
    identity_server, sso_user
):
    mine, bearer = _access(sso_user)
    state, _ = _started(bearer)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    response = _callback(state)
    assert _ok(response).get("step_up") == ["ok"]
    assert _reload(mine).interactive_auth_at is not None
    cleared = response.cookies[BINDING_COOKIE]
    assert cleared.value == "" and cleared["path"] == reverse("auth0_callback")
    assert _ok(_callback(state)).get("step_up") == ["failed"]


def test_a_failed_callback_also_clears_the_binding_cookie(identity_server, sso_user):
    _, bearer = _access(sso_user)
    state, _ = _started(bearer)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    response = _callback(state, binding=None)
    assert response.cookies[BINDING_COOKIE].value == ""


def test_a_row_without_a_binding_is_never_redeemed(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state, _ = _started(bearer)
    SsoStepUpState.objects.update(binding_hash="")
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state, binding="")).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None
