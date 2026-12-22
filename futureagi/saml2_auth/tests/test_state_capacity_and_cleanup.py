"""Real-PostgreSQL concurrency tests for SAML state capacity and cleanup."""

from __future__ import annotations

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event

import pytest
from django.db import connections, transaction
from django.test import override_settings
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from saml2_auth.models import SAMLMetadataModel, SamlLoginAttempt, SamlResponseCandidate
from saml2_auth.services import SamlDenied, admit_attempt, store_candidate
from saml2_auth.tasks import purge_login_state

pytestmark = pytest.mark.django_db(transaction=True)


def _setup_idp(name_suffix: str) -> tuple[Organization, SAMLMetadataModel]:
    org = Organization.objects.create(name=f"SAML Cap Org {name_suffix}")
    idp = SAMLMetadataModel.objects.create(
        name=f"IdP {name_suffix}",
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=f"relay-{name_suffix}-{secrets.token_hex(6)}",
        is_enabled=True,
        organization=org,
        meta="<EntityDescriptor/>",
    )
    return org, idp


def _make_user(org: Organization, tag: str) -> User:
    return User.objects.create_user(
        email=f"saml-cap-{tag}-{secrets.token_hex(4)}@example.com",
        password="testpassword123",
        organization=org,
    )


def _make_attempt(
    org: Organization,
    idp: SAMLMetadataModel,
    user: User,
    *,
    expires_at=None,
) -> SamlLoginAttempt:
    return SamlLoginAttempt.objects.create(
        relay_key=secrets.token_urlsafe(32),
        request_id=f"req-{secrets.token_urlsafe(24)}",
        idp=idp,
        organization=org,
        user_hint=user,
        binder_hash=secrets.token_hex(32),
        next_path="/",
        expires_at=expires_at or (timezone.now() + timedelta(minutes=5)),
    )


@override_settings(SAML_MAX_ATTEMPT_ROWS=3, SAML_MAX_ATTEMPTS_PER_USER_PER_TTL=5)
def test_concurrent_admit_attempt_enforces_global_row_limit():
    org, idp = _setup_idp("attempt-cap")
    users = [_make_user(org, f"u{i}") for i in range(6)]
    barrier = Barrier(len(users))

    def _worker(u: User) -> str:
        try:
            barrier.wait(timeout=10)
            admit_attempt(user=u, idp=idp, binder=f"b-{u.pk}", next_path="/")
            return "admitted"
        except SamlDenied as exc:
            return exc.reason
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(users)) as pool:
        results = list(pool.map(_worker, users))

    assert results.count("admitted") == 3
    assert results.count("capacity") == 3
    assert SamlLoginAttempt.objects.count() == 3


@override_settings(
    SAML_MAX_CANDIDATE_ROWS=3,
    SAML_MAX_CANDIDATE_BYTES=1024 * 1024,
    SAML_MAX_CANDIDATES_PER_ATTEMPT=5,
    SAML_MAX_CANDIDATES_PER_ATTEMPT_LIFETIME=5,
)
def test_concurrent_store_candidate_enforces_global_row_limit():
    org, idp = _setup_idp("cand-row-cap")
    users = [_make_user(org, f"cr{i}") for i in range(6)]
    attempts = [_make_attempt(org, idp, u) for u in users]
    barrier = Barrier(len(attempts))

    def _worker(attempt: SamlLoginAttempt) -> str:
        try:
            barrier.wait(timeout=10)
            store_candidate(attempt=attempt, payload=b"<saml/>")
            return "stored"
        except SamlDenied as exc:
            return exc.reason
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
        results = list(pool.map(_worker, attempts))

    assert results.count("stored") == 3
    assert results.count("capacity") == 3
    assert SamlResponseCandidate.objects.count() == 3


@override_settings(
    SAML_MAX_CANDIDATE_ROWS=20,
    SAML_MAX_CANDIDATE_BYTES=1000,
    SAML_MAX_CANDIDATES_PER_ATTEMPT=5,
    SAML_MAX_CANDIDATES_PER_ATTEMPT_LIFETIME=5,
)
def test_concurrent_store_candidate_enforces_global_byte_limit():
    org, idp = _setup_idp("cand-byte-cap")
    users = [_make_user(org, f"cb{i}") for i in range(4)]
    attempts = [_make_attempt(org, idp, u) for u in users]
    payload = b"x" * 600
    barrier = Barrier(len(attempts))

    def _worker(attempt: SamlLoginAttempt) -> str:
        try:
            barrier.wait(timeout=10)
            store_candidate(attempt=attempt, payload=payload)
            return "stored"
        except SamlDenied as exc:
            return exc.reason
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
        results = list(pool.map(_worker, attempts))

    assert results.count("stored") == 1
    assert results.count("capacity") == 3
    assert SamlResponseCandidate.objects.count() == 1


@override_settings(
    SAML_MAX_CANDIDATE_ROWS=20,
    SAML_MAX_CANDIDATE_BYTES=1024 * 1024,
)
def test_locked_attempt_does_not_monopolize_global_candidate_capacity_lock():
    org, idp = _setup_idp("lock-order")
    u1 = _make_user(org, "lo1")
    u2 = _make_user(org, "lo2")
    attempt_a = _make_attempt(org, idp, u1)
    attempt_b = _make_attempt(org, idp, u2)

    a_locked = Event()
    release_a = Event()

    def _hold_attempt_a() -> None:
        try:
            with transaction.atomic():
                SamlLoginAttempt.objects.select_for_update().get(pk=attempt_a.pk)
                a_locked.set()
                release_a.wait(timeout=10)
        finally:
            connections.close_all()

    def _blocked_store_a() -> str:
        try:
            store_candidate(attempt=attempt_a, payload=b"<a/>")
            return "stored_a"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        holder = pool.submit(_hold_attempt_a)
        assert a_locked.wait(timeout=5)
        try:
            waiter_a = pool.submit(_blocked_store_a)
            # While attempt_a is locked and waiter_a waits on attempt_a's row lock,
            # attempt_b must still store its candidate immediately.
            stored_b = store_candidate(attempt=attempt_b, payload=b"<b/>")
            assert stored_b.attempt_id == attempt_b.pk
        finally:
            release_a.set()
            holder.result(timeout=10)
            assert waiter_a.result(timeout=10) == "stored_a"


def test_purge_login_state_skips_locked_rows_and_preserves_attempts_with_candidates():
    org, idp = _setup_idp("purge-skip")
    u = _make_user(org, "ps")
    past = timezone.now() - timedelta(days=2)
    future = timezone.now() + timedelta(minutes=5)

    locked_attempt = _make_attempt(org, idp, u, expires_at=past)
    free_attempt = _make_attempt(org, idp, u, expires_at=past)
    attempt_with_live_cand = _make_attempt(org, idp, u, expires_at=past)
    live_cand = SamlResponseCandidate.objects.create(
        candidate_key=secrets.token_urlsafe(32),
        attempt=attempt_with_live_cand,
        payload=b"<live/>",
        payload_bytes=7,
        expires_at=future,
    )
    expired_cand = SamlResponseCandidate.objects.create(
        candidate_key=secrets.token_urlsafe(32),
        attempt=free_attempt,
        payload=b"<old/>",
        payload_bytes=6,
        expires_at=past,
    )

    row_locked = Event()
    release_row = Event()

    def _hold_locked_attempt() -> None:
        try:
            with transaction.atomic():
                SamlLoginAttempt.objects.select_for_update().get(pk=locked_attempt.pk)
                row_locked.set()
                release_row.wait(timeout=10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(_hold_locked_attempt)
        assert row_locked.wait(timeout=5)
        try:
            summary = purge_login_state()
        finally:
            release_row.set()
            holder.result(timeout=10)

    assert summary["candidates"] == 1
    assert summary["attempts"] == 1
    assert not SamlResponseCandidate.objects.filter(pk=expired_cand.pk).exists()
    assert not SamlLoginAttempt.objects.filter(pk=free_attempt.pk).exists()
    assert SamlLoginAttempt.objects.filter(pk=locked_attempt.pk).exists()
    assert SamlLoginAttempt.objects.filter(pk=attempt_with_live_cand.pk).exists()
    assert SamlResponseCandidate.objects.filter(pk=live_cand.pk).exists()
