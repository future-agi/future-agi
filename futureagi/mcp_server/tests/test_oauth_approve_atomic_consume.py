"""Concurrent and sequential single-use tests for MCP OAuth approval decisions.

Verifies through the real JWT-authenticated ``/mcp/oauth/approve/`` HTTP
endpoint and cache backend that at most one decision consumes a pending
approval request: overlapping approvals yield one 200 redirect with one stored
authorization code and one 404, and an overlapping denial that consumes the
request first returns the ``access_denied`` redirect while the approval returns
404 without storing any code.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock, local
from urllib.parse import parse_qs, urlsplit

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache, caches
from django.db import connection
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from mcp_server.oauth_provider import (
    APPROVE_PREFIX,
    CODE_PREFIX,
    FutureAGIOAuthProvider,
)
from mcp_server.views import oauth_approve
from tfc.tests.sign_in import SignedInClient
from tfc.utils.api_errors import build_error_envelope

pytestmark = [pytest.mark.integration, pytest.mark.api]

APPROVE_URL = "/mcp/oauth/approve/"
APPROVE_INFO_URL = "/mcp/oauth/approve-info/"
CLIENT_ID = "client-atomic-approve"
REDIRECT_URI = "https://client.example.com/callback"
STATE = "synthetic-state-atomic"
CHALLENGE = "c" * 43
NOT_FOUND_BODY = build_error_envelope(
    "Approval request not found or expired",
    status_code=404,
)


class _CoordinatedCache:
    """Proxy over ``caches["default"]`` that synchronizes concurrent decisions.

    Each cache operation delegates to ``caches["default"]`` in the calling
    thread (matching ``django.core.cache.cache``) while synchronizing two
    overlapping reads before either delete runs and recording delete outcomes
    and stored authorization code keys.
    """

    def __init__(
        self,
        *,
        approve_key: str,
        after_get_barrier: Barrier | None = None,
        first_deleter_role: str | None = None,
        int_delete_return: bool = False,
    ) -> None:
        self.approve_key = approve_key
        self.after_get_barrier = after_get_barrier
        self.first_deleter_role = first_deleter_role
        self.int_delete_return = int_delete_return
        self.first_deleted = Event()
        self.role = local()
        self.lock = Lock()
        self.delete_results: list[bool | int] = []
        self.stored_code_keys: list[str] = []

    def get(self, key, *args, **kwargs):
        value = caches["default"].get(key, *args, **kwargs)
        if key == self.approve_key and self.after_get_barrier is not None:
            self.after_get_barrier.wait(timeout=10)
        return value

    def delete(self, key, *args, **kwargs):
        notify_first = False
        if key == self.approve_key and self.first_deleter_role is not None:
            current_role = getattr(self.role, "current", None)
            if current_role != self.first_deleter_role:
                assert self.first_deleted.wait(timeout=10)
            deleted = caches["default"].delete(key, *args, **kwargs)
            notify_first = current_role == self.first_deleter_role
        else:
            deleted = caches["default"].delete(key, *args, **kwargs)

        result: bool | int = int(bool(deleted)) if self.int_delete_return else deleted
        if key == self.approve_key:
            with self.lock:
                self.delete_results.append(result)
        if notify_first:
            self.first_deleted.set()
        return result

    def set(self, key, value, *args, **kwargs):
        if isinstance(key, str) and key.startswith(CODE_PREFIX):
            with self.lock:
                self.stored_code_keys.append(key)
        return caches["default"].set(key, value, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(caches["default"], name)


def _seed_pending_approval() -> tuple[
    FutureAGIOAuthProvider, OAuthClientInformationFull, str
]:
    provider = FutureAGIOAuthProvider(frontend_url="https://ui.example.com")
    async_to_sync(provider.register_client)(
        OAuthClientInformationFull(
            client_id=CLIENT_ID,
            client_name="Synthetic atomic approve client",
            redirect_uris=[REDIRECT_URI],
        )
    )
    client = async_to_sync(provider.get_client)(CLIENT_ID)
    assert client is not None
    consent_url = async_to_sync(provider.authorize)(
        client,
        AuthorizationParams(
            state=STATE,
            scopes=["evaluations"],
            code_challenge=CHALLENGE,
            redirect_uri=AnyUrl(REDIRECT_URI),
            redirect_uri_provided_explicitly=True,
            resource=None,
        ),
    )
    [request_id] = parse_qs(urlsplit(consent_url).query)["request_id"]
    return provider, client, request_id


def _signed_in_headers(user, workspace) -> dict[str, str]:
    login_client = SignedInClient()
    login_resp = login_client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login_resp.status_code == 200, login_resp.content
    return {
        "HTTP_AUTHORIZATION": f"Bearer {login_resp.json()['access']}",
        "HTTP_X_ORGANIZATION_ID": str(workspace.organization_id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }


def _post_decision(
    headers: dict[str, str],
    request_id: str,
    *,
    approved: bool,
    selected_groups: list[str] | None = None,
):
    payload: dict[str, object] = {"request_id": request_id, "approved": approved}
    if selected_groups is not None:
        payload["selected_groups"] = selected_groups
    client = SignedInClient()
    client.credentials(**headers)
    return client.post(APPROVE_URL, payload, format="json")


@pytest.mark.django_db(transaction=True)
def test_overlapping_approvals_issue_one_code_and_return_one_404(
    monkeypatch, user, workspace
):
    provider, client, request_id = _seed_pending_approval()
    approve_key = f"{APPROVE_PREFIX}{request_id}"
    headers = _signed_in_headers(user, workspace)
    calls = _CoordinatedCache(
        approve_key=approve_key,
        after_get_barrier=Barrier(2, timeout=10),
    )
    monkeypatch.setattr(oauth_approve, "cache", calls)

    def submit_approve(_index: int):
        try:
            return _post_decision(
                headers,
                request_id,
                approved=True,
                selected_groups=["evaluations"],
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit_approve, range(2)))

    assert sorted(resp.status_code for resp in responses) == [200, 404]
    winner = next(resp for resp in responses if resp.status_code == 200)
    loser = next(resp for resp in responses if resp.status_code == 404)

    redirect_url = winner.json()["result"]["redirect_url"]
    assert redirect_url.startswith(f"{REDIRECT_URI}?")
    query = parse_qs(urlsplit(redirect_url).query)
    [code_value] = query["code"]
    assert query["state"] == [STATE]

    assert loser.json() == NOT_FOUND_BODY
    assert "redirect_url" not in loser.content.decode("utf-8")

    assert len(calls.delete_results) == 2
    assert sum(bool(item) for item in calls.delete_results) == 1
    assert calls.stored_code_keys == [f"{CODE_PREFIX}{code_value}"]
    assert cache.get(approve_key) is None

    loaded_code = async_to_sync(provider.load_authorization_code)(client, code_value)
    assert loaded_code is not None
    assert loaded_code.user_id == str(user.id)
    assert loaded_code.organization_id == str(workspace.organization_id)
    assert loaded_code.workspace_id == str(workspace.id)
    assert loaded_code.scopes == ["evaluations"]


@pytest.mark.django_db(transaction=True)
def test_overlapping_denial_and_approval_when_denial_wins_issues_no_code(
    monkeypatch, user, workspace
):
    _provider, _client, request_id = _seed_pending_approval()
    approve_key = f"{APPROVE_PREFIX}{request_id}"
    headers = _signed_in_headers(user, workspace)
    calls = _CoordinatedCache(
        approve_key=approve_key,
        after_get_barrier=Barrier(2, timeout=10),
        first_deleter_role="deny",
    )
    monkeypatch.setattr(oauth_approve, "cache", calls)

    def submit_decision(role_name: str):
        calls.role.current = role_name
        is_approved = role_name == "approve"
        try:
            return _post_decision(headers, request_id, approved=is_approved)
        finally:
            if role_name == "deny":
                calls.first_deleted.set()
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        deny_resp, approve_resp = list(pool.map(submit_decision, ["deny", "approve"]))

    assert deny_resp.status_code == 200, deny_resp.content
    redirect_url = deny_resp.json()["result"]["redirect_url"]
    assert redirect_url.startswith(f"{REDIRECT_URI}?")
    query = parse_qs(urlsplit(redirect_url).query)
    assert query["error"] == ["access_denied"]
    assert query["state"] == [STATE]
    assert "code" not in query

    assert approve_resp.status_code == 404, approve_resp.content
    assert approve_resp.json() == NOT_FOUND_BODY
    assert "redirect_url" not in approve_resp.content.decode("utf-8")

    assert calls.delete_results == [True, False]
    assert calls.stored_code_keys == []
    assert cache.get(approve_key) is None


@pytest.mark.django_db(transaction=True)
def test_overlapping_approval_and_denial_when_approval_wins_denial_returns_404(
    monkeypatch, user, workspace
):
    provider, client, request_id = _seed_pending_approval()
    approve_key = f"{APPROVE_PREFIX}{request_id}"
    headers = _signed_in_headers(user, workspace)
    calls = _CoordinatedCache(
        approve_key=approve_key,
        after_get_barrier=Barrier(2, timeout=10),
        first_deleter_role="approve",
    )
    monkeypatch.setattr(oauth_approve, "cache", calls)

    def submit_decision(role_name: str):
        calls.role.current = role_name
        is_approved = role_name == "approve"
        try:
            return _post_decision(headers, request_id, approved=is_approved)
        finally:
            if role_name == "approve":
                calls.first_deleted.set()
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        approve_resp, deny_resp = list(pool.map(submit_decision, ["approve", "deny"]))

    assert approve_resp.status_code == 200, approve_resp.content
    redirect_url = approve_resp.json()["result"]["redirect_url"]
    query = parse_qs(urlsplit(redirect_url).query)
    [code_value] = query["code"]
    assert query["state"] == [STATE]

    assert deny_resp.status_code == 404, deny_resp.content
    assert deny_resp.json() == NOT_FOUND_BODY

    assert calls.delete_results == [True, False]
    assert calls.stored_code_keys == [f"{CODE_PREFIX}{code_value}"]
    assert cache.get(approve_key) is None
    loaded_code = async_to_sync(provider.load_authorization_code)(client, code_value)
    assert loaded_code is not None


@pytest.mark.django_db(transaction=True)
def test_overlapping_approvals_with_redis_integer_delete_counts(
    monkeypatch, user, workspace
):
    _provider, _client, request_id = _seed_pending_approval()
    approve_key = f"{APPROVE_PREFIX}{request_id}"
    headers = _signed_in_headers(user, workspace)
    calls = _CoordinatedCache(
        approve_key=approve_key,
        after_get_barrier=Barrier(2, timeout=10),
        int_delete_return=True,
    )
    monkeypatch.setattr(oauth_approve, "cache", calls)

    def submit_approve(_index: int):
        try:
            return _post_decision(headers, request_id, approved=True)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit_approve, range(2)))

    assert sorted(resp.status_code for resp in responses) == [200, 404]
    assert sorted(calls.delete_results) == [0, 1]
    assert len(calls.stored_code_keys) == 1
    assert cache.get(approve_key) is None


@pytest.mark.django_db
@pytest.mark.parametrize("first_approved", [True, False], ids=["approve", "deny"])
def test_sequential_replay_after_decision_returns_404_without_new_code(
    monkeypatch, signed_in_client, first_approved
):
    _provider, _client, request_id = _seed_pending_approval()
    approve_key = f"{APPROVE_PREFIX}{request_id}"
    calls = _CoordinatedCache(approve_key=approve_key)
    monkeypatch.setattr(oauth_approve, "cache", calls)

    info_before = signed_in_client.get(APPROVE_INFO_URL, {"request_id": request_id})
    assert info_before.status_code == 200

    first = signed_in_client.post(
        APPROVE_URL,
        {"request_id": request_id, "approved": first_approved},
        format="json",
    )
    assert first.status_code == 200, first.content
    expected_codes = 1 if first_approved else 0
    assert len(calls.stored_code_keys) == expected_codes

    for replay_approved in (True, False):
        replay = signed_in_client.post(
            APPROVE_URL,
            {"request_id": request_id, "approved": replay_approved},
            format="json",
        )
        assert replay.status_code == 404
        assert replay.json() == NOT_FOUND_BODY

    assert len(calls.stored_code_keys) == expected_codes
    info_after = signed_in_client.get(APPROVE_INFO_URL, {"request_id": request_id})
    assert info_after.status_code == 404


@pytest.mark.django_db
def test_invalid_payload_does_not_consume_pending_approval_request(signed_in_client):
    _provider, _client, request_id = _seed_pending_approval()

    invalid = signed_in_client.post(
        APPROVE_URL,
        {"request_id": request_id, "approved": True, "unexpected_field": 1},
        format="json",
    )
    assert invalid.status_code == 400

    info = signed_in_client.get(APPROVE_INFO_URL, {"request_id": request_id})
    assert info.status_code == 200

    valid = signed_in_client.post(
        APPROVE_URL,
        {"request_id": request_id, "approved": True},
        format="json",
    )
    assert valid.status_code == 200, valid.content
    query = parse_qs(urlsplit(valid.json()["result"]["redirect_url"]).query)
    [code_value] = query["code"]
    assert cache.get(f"{CODE_PREFIX}{code_value}") is not None
