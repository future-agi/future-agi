"""The SSO step-up state nonce is single use in the DATABASE, not in a cache.

With more than one replica, a per-replica or evictable cache cannot guarantee single use. Each
nonce is a row (unique nonce, sid, person, expires_at); the callback consumes it with one
DELETE inside a transaction, so a second consume of the same nonce, on any replica, fails.

"Replicas" here are two Django caches with SEPARATE local memory that share only the database.
"""

import time
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models.auth_token import AuthToken
from accounts.services import step_up
from accounts.tests.test_omega_auth_time import _access, _reload
from accounts.tests.test_sso_step_up import (  # noqa: F401  (fixtures and helpers)
    _callback,
    _ok,
    _start,
    _state_of,
    identity_server,
    signing_keys,
    sso_user,
)

pytestmark = pytest.mark.django_db


def _replica(name):
    return override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": f"replica-{name}",
            }
        }
    )


def _nonce_rows():
    from accounts.models.sso_step_up_state import SsoStepUpState

    return SsoStepUpState.objects


def test_a_start_on_one_replica_completes_on_another_and_only_once(
    identity_server, sso_user
):
    mine, bearer = _access(sso_user)
    with _replica("a"):
        state = _state_of(_start(bearer))[1]["state"][0]
    identity_server["issue"](claims={"auth_time": int(time.time())})
    with _replica("b"):
        assert _ok(_callback(state)).get("step_up") == ["ok"]
    assert _reload(mine).interactive_auth_at is not None
    # The same state again, on the replica that started it and on a third: refused.
    AuthToken.no_workspace_objects.filter(pk=mine.pk).update(
        interactive_auth_at=None, step_up_started_at=timezone.now()
    )
    identity_server["issue"](claims={"auth_time": int(time.time())})
    for name in ("a", "c"):
        with _replica(name):
            assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None


def test_the_same_nonce_on_two_replicas_succeeds_on_exactly_one(
    identity_server, sso_user
):
    mine, bearer = _access(sso_user)
    with _replica("a"):
        state = _state_of(_start(bearer))[1]["state"][0]
    results = []
    for name in ("a", "b"):
        identity_server["issue"](claims={"auth_time": int(time.time())})
        with _replica(name):
            results.append(_ok(_callback(state)).get("step_up"))
    assert sorted(results) == [["failed"], ["ok"]]


def test_a_start_leaves_one_row_and_a_completion_consumes_it(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    assert _nonce_rows().count() == 1
    row = _nonce_rows().get()
    assert state == step_up.SSO_STATE_PREFIX + row.nonce
    assert str(row.sid) == str(mine.pk) and str(row.user_id) == str(sso_user.pk)
    assert row.expires_at > timezone.now()
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["ok"]
    assert _nonce_rows().count() == 0


def test_an_expired_nonce_is_refused_and_consumed(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    _nonce_rows().update(expires_at=timezone.now() - timedelta(seconds=1))
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(mine).interactive_auth_at is None
    assert _nonce_rows().count() == 0


def test_a_nonce_stamps_only_the_session_it_names(identity_server, sso_user):
    mine, bearer = _access(sso_user)
    other, other_bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    _state_of(_start(other_bearer))  # another session starts its own
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["ok"]
    assert _reload(mine).interactive_auth_at is not None
    assert _reload(other).interactive_auth_at is None


def test_a_nonce_naming_another_persons_session_is_refused(identity_server, sso_user):
    from accounts.models.user import User

    mine, bearer = _access(sso_user)
    state = _state_of(_start(bearer))[1]["state"][0]
    stranger = User.objects.create_user(
        email="stranger@example.test",
        name="Stranger",
        password="synthetic-password",
        organization=sso_user.organization,
    )
    theirs, _ = _access(stranger)
    _nonce_rows().update(sid=theirs.pk)
    identity_server["issue"](claims={"auth_time": int(time.time())})
    assert _ok(_callback(state)).get("step_up") == ["failed"]
    assert _reload(theirs).interactive_auth_at is None


def test_no_cache_dependency_remains(identity_server, sso_user):
    assert not hasattr(step_up, "cache")
    with override_settings(
        CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
    ):
        mine, bearer = _access(sso_user)
        state = _state_of(_start(bearer))[1]["state"][0]
        identity_server["issue"](claims={"auth_time": int(time.time())})
        assert _ok(_callback(state)).get("step_up") == ["ok"]
    assert _reload(mine).interactive_auth_at is not None


def test_a_start_purges_expired_rows(sso_user):
    mine, bearer = _access(sso_user)
    _state_of(_start(bearer))
    _nonce_rows().update(expires_at=timezone.now() - timedelta(minutes=5))
    _state_of(_start(bearer))
    assert _nonce_rows().count() == 1
    assert _nonce_rows().get().expires_at > timezone.now()
