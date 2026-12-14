"""Peppered hashes of API key secrets: the expand-only step (OME-2302).

Keys keep their plaintext secret; with FI_API_SECRET_PEPPER set each also
stores a hash of it. Every reader accepts the plaintext while there is one and
the hash for a hash-only row, so neither an upgrade nor a rollback opens a
window of refused keys. ``api_secrets backfill`` and ``status`` run after every
migrate.
"""

from __future__ import annotations

import base64
import io
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework import status as http
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import LangfuseBasicAuthentication
from accounts.management.commands import api_secrets
from accounts.models.user import OrgApiKey
from accounts.services.api_key_hash import (
    PEPPER_ENV,
    find_key_by_pair,
    hash_secret,
    secret_matches,
)
from accounts.tests._api_key_tenant import user_key_tenant
from mcp_server import mcp_app
from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    guarded_management_command,
)
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

USER_INFO_URL = "/accounts/user-info/"
# fi-collector's pkg/auth/key_hash_test.go pins the same vector.
VECTOR_PEPPER = "pepper-for-tests"
VECTOR_SECRET = "0123456789abcdef0123456789abcdef"
VECTOR_DIGEST = "h1$a6d22dca8c4fcf01cf6f462c16a423a33f2b564966a42598f9f3c41a2a4a6f5e"


@pytest.fixture
def no_pepper(monkeypatch):
    monkeypatch.delenv(PEPPER_ENV, raising=False)


@pytest.fixture
def with_pepper(monkeypatch):
    monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    return VECTOR_PEPPER.encode()


def _stored(key: OrgApiKey) -> tuple[str, str | None]:
    return (
        OrgApiKey._base_manager.filter(pk=key.pk)
        .values_list("secret_key", "secret_hash")
        .get()
    )


def _make_hash_only(key: OrgApiKey) -> str:
    """Store ``key`` as a later release would: its hash and no plaintext."""
    secret = key.secret_key
    OrgApiKey._base_manager.filter(pk=key.pk).update(
        secret_key="", secret_hash=hash_secret(secret, VECTOR_PEPPER.encode())
    )
    return secret


def _system_key(organization, workspace) -> OrgApiKey:
    return OrgApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, type="system"
    )


def _basic_request(api_key: str, secret: str):
    encoded = base64.b64encode(f"{api_key}:{secret}".encode()).decode("ascii")
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = {}
    request.GET = {}
    request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}
    return request


# --- the hash ---------------------------------------------------------------


def test_hash_matches_the_collector_vector():
    assert hash_secret(VECTOR_SECRET, VECTOR_PEPPER.encode()) == VECTOR_DIGEST


def test_no_hash_without_a_pepper_or_a_secret(monkeypatch):
    monkeypatch.delenv(PEPPER_ENV, raising=False)
    assert hash_secret(VECTOR_SECRET) is None
    monkeypatch.setenv(PEPPER_ENV, "   ")
    assert hash_secret(VECTOR_SECRET) is None
    monkeypatch.setenv(PEPPER_ENV, f"  {VECTOR_PEPPER}\n")
    assert hash_secret(VECTOR_SECRET) == VECTOR_DIGEST
    assert hash_secret("") is None


@pytest.mark.parametrize(
    "stored, stored_hash, presented, pepper_set, expected",
    [
        (VECTOR_SECRET, None, VECTOR_SECRET, False, True),
        (VECTOR_SECRET, None, "wrong", True, False),
        # The plaintext decides: a stale hash opens nothing.
        (VECTOR_SECRET, "h1$" + "0" * 64, VECTOR_SECRET, True, True),
        (VECTOR_SECRET, VECTOR_DIGEST, "other", True, False),
        ("", VECTOR_DIGEST, VECTOR_SECRET, True, True),
        ("", VECTOR_DIGEST, "wrong", True, False),
        ("", VECTOR_DIGEST, VECTOR_SECRET, False, False),
        ("", None, VECTOR_SECRET, True, False),
        ("", "", "", True, False),
        (VECTOR_SECRET, None, "", True, False),
        ("", VECTOR_DIGEST, "", True, False),
        # A non-ASCII secret is compared, not refused with an error.
        (VECTOR_SECRET, None, "sécret", True, False),
        ("", VECTOR_DIGEST, "sécret", True, False),
    ],
)
def test_secret_matches(
    monkeypatch, stored, stored_hash, presented, pepper_set, expected
):
    if pepper_set:
        monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    else:
        monkeypatch.delenv(PEPPER_ENV, raising=False)
    assert secret_matches(stored, stored_hash, presented) is expected


# --- the write path ---------------------------------------------------------


@pytest.mark.django_db
def test_saves_write_the_hash_of_the_secret(with_pepper, organization, workspace):
    key = _system_key(organization, workspace)
    assert _stored(key) == (key.secret_key, hash_secret(key.secret_key, with_pepper))

    # A partial save that writes the secret writes its hash too.
    key.secret_key = uuid.uuid4().hex
    key.save(update_fields=["secret_key"])
    assert _stored(key) == (key.secret_key, hash_secret(key.secret_key, with_pepper))

    # One that does not write the secret leaves the hash alone.
    OrgApiKey._base_manager.filter(pk=key.pk).update(secret_hash=None)
    key.enabled = False
    key.save(update_fields=["enabled"])
    assert _stored(key)[1] is None


@pytest.mark.django_db
def test_without_a_pepper_nothing_is_hashed_and_a_changed_secret_drops_its_hash(
    monkeypatch, organization, workspace
):
    monkeypatch.delenv(PEPPER_ENV, raising=False)
    key = _system_key(organization, workspace)
    assert _stored(key) == (key.secret_key, None)

    monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    key.save()
    assert _stored(key)[1] == hash_secret(key.secret_key)

    monkeypatch.delenv(PEPPER_ENV)
    key.secret_key = uuid.uuid4().hex
    key.save()
    assert _stored(key) == (key.secret_key, None)


@pytest.mark.django_db
def test_a_hash_only_row_is_not_given_a_new_secret(
    with_pepper, organization, workspace
):
    key = _system_key(organization, workspace)
    _make_hash_only(key)
    stored_hash = _stored(key)[1]

    key = OrgApiKey._base_manager.get(pk=key.pk)
    key.name = "renamed"
    key.save()

    assert _stored(key) == ("", stored_hash)


# --- the readers ------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("pepper_set", [False, True])
def test_api_key_header_accepts_the_plaintext_with_or_without_pepper(
    monkeypatch, api_client, user, organization, workspace, pepper_set
):
    if pepper_set:
        monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    else:
        monkeypatch.delenv(PEPPER_ENV, raising=False)
    key = _system_key(organization, workspace)

    ok = api_client.get(
        USER_INFO_URL, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
    )
    wrong = api_client.get(
        USER_INFO_URL, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY="wrong"
    )

    assert ok.status_code == http.HTTP_200_OK
    assert wrong.status_code == http.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_api_key_header_accepts_a_hash_only_key_with_the_pepper(
    monkeypatch, api_client, user, organization, workspace
):
    monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    key = _system_key(organization, workspace)
    secret = _make_hash_only(key)

    def get(value):
        return api_client.get(
            USER_INFO_URL, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=value
        )

    assert get(secret).status_code == http.HTTP_200_OK
    assert get("wrong").status_code == http.HTTP_401_UNAUTHORIZED

    monkeypatch.delenv(PEPPER_ENV)
    assert get(secret).status_code == http.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_a_wrong_secret_does_not_reveal_an_expired_key(
    with_pepper, api_client, user, organization, workspace
):
    key = _system_key(organization, workspace)
    OrgApiKey._base_manager.filter(pk=key.pk).update(
        expires_at=timezone.now() - timedelta(hours=1)
    )

    wrong = api_client.get(
        USER_INFO_URL, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY="wrong"
    )

    assert wrong.status_code == http.HTTP_401_UNAUTHORIZED
    assert "expired" not in wrong.content.decode().lower()


@pytest.mark.django_db
def test_langfuse_basic_auth_accepts_plaintext_and_hash_only_keys(with_pepper):
    key, user = user_key_tenant(key_type="user", active=True)
    auth = LangfuseBasicAuthentication()
    try:
        authenticated, _ = auth.authenticate(
            _basic_request(key.api_key, key.secret_key)
        )
        assert authenticated == user
        clear_workspace_context()

        secret = _make_hash_only(key)
        authenticated, _ = auth.authenticate(_basic_request(key.api_key, secret))
        assert authenticated == user
        clear_workspace_context()

        with pytest.raises(AuthenticationFailed, match="Invalid API key or secret key"):
            auth.authenticate(_basic_request(key.api_key, "wrong"))
    finally:
        clear_workspace_context()


@pytest.mark.django_db
def test_mcp_accepts_plaintext_and_hash_only_keys(with_pepper):
    key, user = user_key_tenant(key_type="mcp", active=True)
    try:
        context = mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)
        assert context is not None and context.user == user
        mcp_app._clear_context()

        secret = _make_hash_only(key)
        context = mcp_app._authenticate_and_set_context(key.api_key, secret)
        assert context is not None and context.user == user
        mcp_app._clear_context()

        assert mcp_app._authenticate_and_set_context(key.api_key, "wrong") is None
    finally:
        mcp_app._clear_context()
        clear_workspace_context()


@pytest.mark.django_db
def test_find_key_by_pair_refuses_deleted_and_empty(
    with_pepper, organization, workspace
):
    key = _system_key(organization, workspace)
    queryset = OrgApiKey._base_manager.all()
    assert find_key_by_pair(queryset, key.api_key, key.secret_key).pk == key.pk
    for api_key, secret in ((key.api_key, ""), ("", key.secret_key), (None, None)):
        with pytest.raises(OrgApiKey.DoesNotExist):
            find_key_by_pair(queryset, api_key, secret)
    OrgApiKey._base_manager.filter(pk=key.pk).update(deleted=True)
    with pytest.raises(OrgApiKey.DoesNotExist):
        find_key_by_pair(queryset, key.api_key, key.secret_key)


# --- backfill and status ----------------------------------------------------


def _one_key_of_each_type(organization, workspace, user) -> list[OrgApiKey]:
    def make(key_type, **extra):
        return OrgApiKey.no_workspace_objects.create(
            name=f"{key_type} key",
            organization=organization,
            workspace=workspace,
            type=key_type,
            **extra,
        )

    keys = [
        make("system"),
        make("user", user=user),
        make("mcp", user=user),
        make("ingest", simulation_agent_id=uuid.uuid4()),
        make("platform_emit"),
        make(
            "coding_agent",
            minted_by=user,
            simulation_environment_id=uuid.uuid4(),
        ),
        make("rl_trainer", minted_by=user),
        # Soft-deleted keys are hashed too: they can be restored.
        make("user", user=user, deleted=True),
    ]
    assert {key.type for key in keys} == {
        choice for choice, _ in OrgApiKey._meta.get_field("type").choices
    }
    return keys


def _status(out=None):
    call_command("api_secrets", "status", stdout=out or io.StringIO())


@pytest.mark.django_db
def test_backfill_hashes_every_key_type_and_status_then_passes(
    monkeypatch, user, organization, workspace
):
    monkeypatch.delenv(PEPPER_ENV, raising=False)
    keys = _one_key_of_each_type(organization, workspace, user)
    # A secret changed behind save() leaves a stale hash.
    stale = keys[0]
    monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    stale.save()
    OrgApiKey._base_manager.filter(pk=stale.pk).update(secret_key=uuid.uuid4().hex)

    out = io.StringIO()
    with pytest.raises(CommandError, match="unhashed or stale"):
        _status(out)
    assert f"all {len(keys)} 0 {len(keys) - 1} 1 0 0" in out.getvalue()

    out = io.StringIO()
    call_command("api_secrets", "backfill", "--batch-size", "3", stdout=out)
    assert f"hashed {len(keys)} key(s)" in out.getvalue()

    for key in keys:
        secret, stored_hash = _stored(key)
        assert stored_hash == hash_secret(secret, VECTOR_PEPPER.encode())

    out = io.StringIO()
    _status(out)
    assert f"all {len(keys)} {len(keys)} 0 0 0 0" in out.getvalue()

    # Idempotent: a second run writes nothing.
    out = io.StringIO()
    call_command("api_secrets", "backfill", stdout=out)
    assert "hashed 0 key(s)" in out.getvalue()


@pytest.mark.django_db
def test_backfill_hashes_a_key_inserted_behind_its_cursor(
    monkeypatch, with_pepper, organization, workspace
):
    first = _system_key(organization, workspace)
    OrgApiKey._base_manager.filter(pk=first.pk).update(secret_hash=None)
    real_hash = api_secrets.hash_secret
    inserted: list[OrgApiKey] = []

    def hash_and_insert(secret, key=None):
        if not inserted:
            # The lowest possible id: behind the cursor of the running pass.
            late = OrgApiKey.no_workspace_objects.create(
                id=uuid.UUID(int=0),
                organization=organization,
                workspace=workspace,
                type="user",
            )
            OrgApiKey._base_manager.filter(pk=late.pk).update(secret_hash=None)
            inserted.append(late)
        return real_hash(secret, key)

    monkeypatch.setattr(api_secrets, "hash_secret", hash_and_insert)

    written, failed = api_secrets.backfill(with_pepper, batch_size=1)

    assert failed == {}
    assert written == 2
    late_secret, late_hash = _stored(inserted[0])
    assert late_hash == real_hash(late_secret, with_pepper)


@pytest.mark.django_db
def test_backfill_reports_a_failed_key_by_id_only(
    monkeypatch, with_pepper, organization, workspace
):
    good = _system_key(organization, workspace)
    bad = OrgApiKey.no_workspace_objects.create(
        organization=organization, workspace=workspace, type="user"
    )
    OrgApiKey._base_manager.filter(pk__in=[good.pk, bad.pk]).update(secret_hash=None)
    real_hash = api_secrets.hash_secret

    def failing(secret, key=None):
        if secret == bad.secret_key:
            raise RuntimeError("boom")
        return real_hash(secret, key)

    monkeypatch.setattr(api_secrets, "hash_secret", failing)
    out, err = io.StringIO(), io.StringIO()

    with pytest.raises(CommandError, match="1 key\\(s\\) could not be hashed"):
        call_command("api_secrets", "backfill", stdout=out, stderr=err)

    assert f"key {bad.pk} failed (RuntimeError)" in err.getvalue()
    printed = out.getvalue() + err.getvalue()
    for value in (good.secret_key, bad.secret_key, VECTOR_PEPPER):
        assert value not in printed
    assert _stored(good)[1] == real_hash(good.secret_key, with_pepper)


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["backfill", "status"])
def test_without_a_pepper_both_actions_say_so_and_pass(
    no_pepper, organization, workspace, action
):
    _system_key(organization, workspace)
    out = io.StringIO()
    call_command("api_secrets", action, stdout=out)
    assert "pepper not configured" in out.getvalue()


def test_an_action_is_required():
    with pytest.raises(CommandError, match="backfill or api_secrets status"):
        call_command("api_secrets")


# --- the startup guard ------------------------------------------------------


def test_only_the_exact_status_form_runs_during_mutation_free_startup():
    assert "api_secrets" in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert guarded_management_command(["manage.py", "api_secrets", "status"]) is None
    for argv in (
        ["manage.py", "api_secrets", "backfill"],
        ["manage.py", "api_secrets"],
        ["manage.py", "api_secrets", "status", "--batch-size", "1"],
        ["manage.py", "api_secrets", "status", "backfill"],
    ):
        assert guarded_management_command(argv) == "api_secrets"


# --- the bootstrap gate, against the database --------------------------------


@pytest.mark.django_db
def test_the_bootstrap_gate_hashes_every_key(
    monkeypatch, with_pepper, organization, workspace
):
    from tfc.management.commands.bootstrap_install import api_secret_gate

    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    key = _system_key(organization, workspace)
    OrgApiKey._base_manager.filter(pk=key.pk).update(secret_hash=None)
    logged: list[str] = []

    api_secret_gate(logged.append)

    assert _stored(key)[1] == hash_secret(key.secret_key, with_pepper)
    assert not any("failed" in line for line in logged)


def test_backfill_and_status_read_the_primary(
    lagging_replica,  # noqa: F811
    settings,
    monkeypatch,
):
    from accounts.tests._api_key_tenant import make_organization

    monkeypatch.setenv(PEPPER_ENV, VECTOR_PEPPER)
    settings.READ_REPLICA_OPT_IN = ["OrgApiKey"]
    organization = make_organization()
    lagging_replica.freeze()
    # Written after the replica stopped applying changes.
    key = OrgApiKey.no_workspace_objects.create(organization=organization, type="user")
    OrgApiKey._base_manager.filter(pk=key.pk).update(secret_hash=None)

    with lagging_replica.capture() as replica_queries:
        written, failed = api_secrets.backfill(VECTOR_PEPPER.encode(), batch_size=10)
        counts = api_secrets.status(VECTOR_PEPPER.encode())

    assert len(replica_queries) == 0
    assert (written, failed) == (1, {})
    assert counts["user"]["hashed"] == 1
    assert counts["user"]["unhashed"] == 0
