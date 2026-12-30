"""Sign-ins with one passkey, and its removal, run one after the other."""

import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connections, transaction

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.services.webauthn_service import verify_authentication

VERIFIER = "accounts.services.webauthn_service.verify_authentication_response"

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def passkey(signed_in_client, user):
    """A passkey of ``user``.

    ``signed_in_client`` comes first: with a second factor on file, a password
    sign-in answers with a challenge instead of a token.
    """
    return WebAuthnCredential.objects.create(
        user=user,
        name="Laptop",
        credential_id="c3ludGhldGljLWNyZWRlbnRpYWwtaWQ",
        public_key="c3ludGhldGljLXB1YmxpYy1rZXk",
        sign_count=0,
    )


def _verified(new_sign_count):
    return SimpleNamespace(new_sign_count=new_sign_count)


def _check(passkey, user=None):
    return verify_authentication(
        {"id": passkey.credential_id}, b"synthetic-challenge", user=user
    )


def _start(pool, call):
    """Run ``call`` on its own database connection; return its result and pid."""
    worker_pid = Queue()

    def run():
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                worker_pid.put(cursor.fetchone()[0])
            return call()
        finally:
            connections.close_all()

    result = pool.submit(run)
    return result, worker_pid.get(timeout=10)


def _wait_until_blocked(result, pid):
    """Return once the other connection waits for this transaction."""
    deadline = time.monotonic() + 10
    with connections["default"].cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
            if cursor.fetchone()[0]:
                return
            assert not result.done(), "the request must wait for this transaction"
            time.sleep(0.05)
    pytest.fail("the request did not wait for this transaction")


@pytest.mark.parametrize("for_known_user", [False, True])
def test_sign_in_that_waits_for_a_removal_is_refused(passkey, user, for_known_user):
    with (
        patch(VERIFIER, return_value=_verified(1)) as verifier,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        with transaction.atomic():
            passkey.delete()
            result, pid = _start(
                pool, lambda: _check(passkey, user if for_known_user else None)
            )
            _wait_until_blocked(result, pid)
        with pytest.raises(WebAuthnCredential.DoesNotExist):
            result.result(timeout=10)

    verifier.assert_not_called()
    stored = WebAuthnCredential.all_objects.get(pk=passkey.pk)
    assert stored.deleted is True
    assert stored.sign_count == 0
    assert stored.last_used_at is None


def test_sign_in_compares_with_the_count_of_the_sign_in_it_waited_for(passkey, user):
    with (
        patch(VERIFIER, side_effect=[_verified(7), _verified(8)]) as verifier,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        with transaction.atomic():
            _check(passkey)
            result, pid = _start(pool, lambda: _check(passkey))
            _wait_until_blocked(result, pid)
        signed_in, _ = result.result(timeout=10)

    assert signed_in == user
    compared_with = [
        call.kwargs["credential_current_sign_count"] for call in verifier.call_args_list
    ]
    assert compared_with == [0, 7]
    passkey.refresh_from_db()
    assert passkey.sign_count == 8


def test_removal_that_waits_for_a_sign_in_keeps_what_it_recorded(
    passkey, signed_in_client
):
    with (
        patch(VERIFIER, return_value=_verified(7)),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        with transaction.atomic():
            _check(passkey)
            result, pid = _start(
                pool,
                lambda: signed_in_client.delete(f"/accounts/passkeys/{passkey.id}/"),
            )
            _wait_until_blocked(result, pid)
        response = result.result(timeout=10)

    assert response.status_code == 204
    stored = WebAuthnCredential.all_objects.get(pk=passkey.pk)
    assert stored.deleted is True
    assert stored.sign_count == 7
    assert stored.last_used_at is not None


def test_second_removal_finds_no_passkey(passkey, signed_in_client):
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            passkey.delete()
            result, pid = _start(
                pool,
                lambda: signed_in_client.delete(f"/accounts/passkeys/{passkey.id}/"),
            )
            _wait_until_blocked(result, pid)
        response = result.result(timeout=10)

    assert response.status_code == 404
    assert not AuditLog.objects.filter(
        action=AuditAction.PASSKEY_DELETED, target_id=passkey.id
    ).exists()
