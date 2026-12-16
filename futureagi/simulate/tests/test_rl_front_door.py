"""An outside trainer's stock ORS client, through Platform's front door, to a faked sandbox."""

import json
import tarfile
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from minio.error import S3Error
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessSuiteMember,
    HarnessSuiteRelease,
    RlSession,
)
from simulate.models.harness_versioning import HashKind
from simulate.services import harness_releases, harness_usage, rl_sessions
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.services.hosted_sandbox import SandboxNotFoundError, SandboxPreview
from simulate.tests.test_harness_locked_versions import (
    _environment,
    _scenarios,
    _suite,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/rl/v1"
ENV = "retail"
SENTINEL = "SENTINEL-hidden-check-7f3a91"


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


# --- the faked sandbox: a provider and an in-process ORS server ---------------------------


class _Response:
    def __init__(self, status, body=b"", content_type="application/json"):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = {"Content-Type": content_type}
        if content_type != "text/event-stream":
            self.headers["Content-Length"] = str(len(self.content))
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"upstream {self.status_code}")

    def iter_content(self, chunk_size=None):
        # Two chunks, so the relay is seen streaming rather than passing one blob.
        middle = len(self.content) // 2
        yield from (
            part for part in (self.content[:middle], self.content[middle:]) if part
        )

    def close(self):
        pass


def _sse(*events):
    return "".join(f"event: {name}\ndata: {data}\n\n" for name, data in events).encode()


class FakeSandbox:
    """A stand-in for ALK's RL sandbox, holding the bearer it was started with."""

    URL = "https://8788-sbx.example"

    def __init__(self, token, unserved=None, serve_refusal=None):
        self.token = token
        self.unserved = unserved or {}
        self.serve_refusal = serve_refusal
        self.served = None
        self.created = None
        # Statuses the next `/create` calls fail with, before any episode is made.
        self.create_failures = []
        self.sessions = {}
        self.seen_headers = []
        self.paths = []
        self.seen_queries = []
        # The tool calls this sandbox's world received.
        self.calls = []
        # The usage record the terminal answer carries as `futureagi_usage`, when set: the
        # sandbox makes it with the chat simulation's own `_record_text_usage`.
        self.usage = None
        # Whether the terminal answer says the episode was graded.
        self.graded = True

    def handle(self, method, url, headers, body):
        self.seen_headers.append(dict(headers))
        path, _, query = url.removeprefix(self.URL + "/").partition("?")
        self.seen_queries.append(query)
        self.paths.append(path)
        # ALK's sandbox serves /health without the token; every other route needs it.
        if path == "health":
            return _Response(200, {"status": "ok", "isolation": "per_user"})
        if headers.get("Authorization") != f"Bearer {self.token}":
            return _Response(401, {"detail": "invalid token"})
        if path == "rl/serve":
            request = json.loads(body)
            self.served = request
            if self.serve_refusal is not None:
                # As a validation error quotes the request it refused.
                return _Response(422, {"detail": self.serve_refusal(request)})
            return _Response(
                200,
                {
                    "environment": request["environment"],
                    "tasks": 20,
                    "lanes": request.get("lanes", 1),
                    "unserved": self.unserved,
                },
            )
        if path == "create_session":
            sid = uuid.uuid4().hex
            self.sessions[sid] = {"finished": False}
            return _Response(
                200, _sse(("task_id", sid), ("end", "")), "text/event-stream"
            )
        sid = headers.get("X-Session-ID")
        if sid not in self.sessions:
            return _Response(404, {"detail": f"unknown session {sid}"})
        if path == "ping":
            return _Response(200, {"status": "ok"})
        env = self.served["environment"]
        if path == "create":
            if self.create_failures:
                return _Response(
                    self.create_failures.pop(0), {"detail": "create failed"}
                )
            # As ALK's sandbox: a session holds one episode, and a second `/create` is a 400.
            if self.sessions[sid].get("episode"):
                return _Response(400, {"detail": "Session already exists"})
            self.sessions[sid]["episode"] = True
            self.created = json.loads(body)
            return _Response(200, {"sid": sid})
        if path == f"{env}/task_tools":
            return _Response(
                200,
                {
                    "tools": [
                        {
                            "name": "lookup_order",
                            "description": "",
                            "input_schema": {"type": "object", "properties": {}},
                        }
                    ],
                    "terminal_tool": {"name": "end_conversation", "arg": None},
                },
            )
        if path == f"{env}/prompt":
            return _Response(200, [{"type": "text", "text": "Hi, my order is late."}])
        if path == f"{env}/call":
            name = json.loads(body)["name"]
            self.calls.append(json.loads(body))
            finished = name == "end_conversation"
            metadata: dict[str, Any] = (
                {"futureagi_grading": {"graded": self.graded}} if finished else {}
            )
            if finished and self.usage is not None:
                metadata["futureagi_usage"] = {
                    "action": "text_call",
                    "scenario_key": "ep-1",
                    "amount": self.usage,
                    "funding": "platform",
                    "outcome": "completed",
                    "failure_domain": None,
                    "occurred_at": "2026-12-03T10:00:00+00:00",
                }
            result = {
                "ok": True,
                "output": {
                    "blocks": [{"type": "text", "text": "done"}],
                    "metadata": metadata or None,
                    "reward": 1.0 if finished and self.graded else None,
                    "finished": finished,
                },
            }
            return _Response(
                200,
                _sse(("task_id", "t1"), ("end", json.dumps(result))),
                "text/event-stream",
            )
        if path in ("delete", "delete_session"):
            return _Response(200, {"sid": sid})
        return _Response(404, {"detail": "not found"})


class FakeProvider:
    max_egress_domains = None
    create_timeout_seconds = 1

    def __init__(self):
        self.sandboxes = {}
        self.server = None
        # Every sandbox started, each with its own world and token; `server` is the latest.
        self.servers = []
        self.deleted = []
        self.fail_delete = False
        self.unserved = {}
        self.serve_refusal = None
        self.launch_env = None
        self.uploads = {}
        self.commands = []

    def create(self, spec, *, timeout):
        # Never reused: a sandbox made after a deletion gets a new id, as a provider's does.
        sandbox = SimpleNamespace(id=f"sbx-{len(self.sandboxes) + len(self.deleted)}")
        provider = self

        def exec_(command, timeout=None):
            provider.commands.append(command)
            return SimpleNamespace(exit_code=0, result="")

        def execute_session_command(name, request):
            provider.launch_env = dict(request.env)
            provider.server = FakeSandbox(
                request.env["ALK_SANDBOX_TOKEN"],
                provider.unserved,
                provider.serve_refusal,
            )
            provider.servers.append(provider.server)

        sandbox.fs = SimpleNamespace(
            upload_file=lambda body, path: self.uploads.__setitem__(path, body)
        )
        sandbox.process = SimpleNamespace(
            exec=exec_,
            create_session=lambda name: None,
            execute_session_command=execute_session_command,
        )
        self.sandboxes[sandbox.id] = sandbox
        return sandbox

    def get(self, sandbox_id, *, request_timeout=None):
        if sandbox_id not in self.sandboxes:
            raise SandboxNotFoundError("gone")
        return self.sandboxes[sandbox_id]

    def delete(self, sandbox, *, timeout, wait):
        if self.fail_delete:
            raise RuntimeError("provider is down")
        self.deleted.append(sandbox.id)
        self.sandboxes.pop(sandbox.id)
        return True

    def create_preview_url(self, sandbox, port, *, expires_in_seconds):
        return SandboxPreview(
            url=FakeSandbox.URL, headers={"X-Provider-Access": "provider-only"}
        )


@pytest.fixture
def provider(monkeypatch):
    from simulate.services import hosted_harness_gateway, hosted_sandbox

    # The platform's model routing for the simulated customer, as a deployment configures it.
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_platform_simulator_material",
        lambda: {"AGENTCC_BASE_URL": "https://gateway.example", "AGENTCC_API_KEY": "k"},
    )

    fake = FakeProvider()
    monkeypatch.setattr(hosted_sandbox, "get_sandbox_provider", lambda: fake)
    # Each test's provider starts its sandboxes at sbx-0, so no address carries over.
    monkeypatch.setattr(rl_sessions, "_PREVIEWS", {})

    def call(method, url, headers=None, data=b"", json=None, **_kwargs):
        body = data if json is None else __import__("json").dumps(json)
        # A call reaches the sandbox its bearer belongs to, as each real sandbox has its own address.
        bearer = (headers or {}).get("Authorization", "")
        server = next(
            (one for one in fake.servers if bearer == f"Bearer {one.token}"),
            fake.server,
        )
        assert server is not None, "no sandbox is up to take the call"
        return server.handle(method, url, headers or {}, body or b"")

    monkeypatch.setattr(
        rl_sessions.requests,
        "request",
        lambda method, url, **kw: call(method, url, **kw),
    )
    monkeypatch.setattr(
        rl_sessions.requests, "get", lambda url, **kw: call("GET", url, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "post", lambda url, **kw: call("POST", url, **kw)
    )
    # The boot and tool discovery run inline instead of as workflows.
    monkeypatch.setattr(rl_sessions, "_start_boot", rl_sessions.boot)
    monkeypatch.setattr(
        rl_sessions,
        "_start_tools_discovery",
        lambda _base_key, **kw: rl_sessions.run_tools_discovery(**kw),
    )
    return fake


# --- a locked, published environment and the trainer's key -------------------------------


def published_lock(user, workspace, storage, monkeypatch):
    """A locked environment published as sealed releases: the conftest's ``lock``."""
    environment = _environment(user, workspace, storage)
    _suite(environment, _scenarios(20))
    lock_version(
        environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    # A private check in the scenario data Platform holds.
    HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=environment.suite_version_id
    ).update(content={"hidden_check": SENTINEL})
    archives = {
        "releases/env": b"environment release archive",
        "releases/suite": f"suite release archive {SENTINEL}".encode(),
    }
    monkeypatch.setattr(harness_releases, "_download", archives.__getitem__)
    release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=environment.organization,
        digest="sha256:" + "e" * 64,
        name=ENV,
        object_key="releases/env",
        manifest={},
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=environment.organization,
        digest="sha256:" + "a" * 64,
        name="retail_base",
        environment=release,
        object_key="releases/suite",
        manifest={},
    )
    locked = HarnessLockedVersion.no_workspace_objects.get(environment=environment)
    # As an environment started from a prebuilt one locks (future-agi#5143): its versions
    # index the sealed releases, each hashed as its release's digest.
    for version, digest in (
        (locked.environment_version, release.digest),
        (locked.suite_version, suite.digest),
    ):
        version.hash, version.hash_kind = digest, HashKind.RELEASE
        version.save(update_fields=["hash", "hash_kind"])
    return HarnessLockedVersion.no_workspace_objects.get(id=locked.id)


class _Client(APIClient):
    """Starts every request from an empty tenant scope, as production's middleware does;
    the test settings leave that middleware out."""

    def request(self, **kwargs):
        clear_workspace_context()
        return super().request(**kwargs)


def _key(organization, workspace, user, kind="user"):
    # An rl_trainer key acts as its minter and names no user, as minting makes it.
    owner = {"minted_by": user} if kind == "rl_trainer" else {"user": user}
    return OrgApiKey.no_workspace_objects.create(
        name="trainer",
        organization=organization,
        workspace=workspace,
        type=kind,
        **owner,
    )


def trainer_client(user, workspace, kind="user"):
    """A stock client holding a ``kind`` key of ``workspace``: the conftest's ``trainer``."""
    key = _key(workspace.organization, workspace, user, kind)
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    return client


def _tenant():
    organization = Organization.objects.create(name="Other Organization")
    user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    key = _key(organization, workspace, user)
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    return client


# --- what a stock client does ------------------------------------------------------------


def _content(response):
    return b"".join(response) if response.streaming else response.content


def _events(body):
    events, name = [], None
    for line in body.decode().splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            events.append((name, line[5:].strip()))
    return events


# What the SDK and the reference ORS client send on a streamed call.
STREAM = {"HTTP_ACCEPT": "text/event-stream"}


def _open(client, env=ENV):
    response = client.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=env, **STREAM)
    assert response.status_code == 200, _content(response)
    assert response["Content-Type"] == "text/event-stream"
    events = dict(_events(_content(response)))
    return events["task_id"]


def _call(client, method, path, sid, body=None, env=ENV):
    send = getattr(client, method)
    return send(
        f"{BASE}{path}",
        body if body is not None else {},
        format="json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_DEPLOYMENT=env,
    )


def _create(client, sid, body, env=ENV):
    """`/create` as the stock client sends it, riding out 503 starting."""
    for _ in range(3):
        response = _call(client, "post", "/create", sid, body, env=env)
        if not (
            response.status_code == 503
            and response.get("X-Backend-State") == "starting"
        ):
            return response
    return response


def _seen(*responses):
    return b"".join(_content(response) for response in responses)


def authored(lock, name):
    """The conftest's lock as an environment authored from an agent locks it: its versions
    hash their trees and index no release."""
    for version in (lock.environment_version, lock.suite_version):
        version.hash_kind = HashKind.TREE_V1
        version.save(update_fields=["hash_kind"])
    lock.environment.name = name
    lock.environment.save(update_fields=["name", "updated_at"])
    return HarnessLockedVersion.no_workspace_objects.get(id=lock.id)


class TestServedName:
    """One ORS name per lock, for path A and path B alike."""

    def test_a_lock_of_releases_keeps_its_releases_name(self, lock):
        lock.environment.name = "what the user called it"
        lock.environment.save(update_fields=["name", "updated_at"])
        assert rl_sessions.served_name(lock) == ENV
        assert rl_sessions.Playable.of(lock).name == ENV

    def test_a_lock_of_an_authored_environment_is_named_as_its_environment(self, lock):
        built = authored(lock, "packaged chat")
        assert rl_sessions.served_name(built) == "packaged chat"
        assert rl_sessions.Playable.of(built).name == "packaged chat"


class TestStockClientFlow:
    def test_discovery_episode_reward_and_close(self, trainer, lock, provider):
        listed = trainer.get(f"{BASE}/list_environments")
        assert listed.json() == [ENV]

        # Discovery: the stock client opens a session to list splits and tasks.
        sid = _open(trainer)
        splits = _call(trainer, "get", "/splits", sid)
        tasks = _call(trainer, "post", "/tasks", sid, {"split": "train"})
        assert splits.json() == [{"name": "train", "type": "train"}]
        train = tasks.json()["tasks"]
        roster = rl_sessions.Playable.of(lock).roster
        assert train == sorted(k for k, s in roster.items() if s == "train")
        assert provider.server is None  # Listing tasks starts no sandbox.
        assert _call(trainer, "post", "/delete_session", sid).status_code == 200

        # An episode.
        sid = _open(trainer)
        created = _create(trainer, sid, {"split": "train", "index": 0})
        assert created.status_code == 200, created.content
        assert created.json() == {"sid": sid}
        assert provider.server.served == {
            "environment": ENV,
            "bundle_root": rl_sessions.BUNDLE_ROOT,
            "roster": dict(roster),
        }
        assert provider.launch_env["ALK_SANDBOX_RL_SERVE"] == "1"
        assert provider.launch_env["AGENTCC_API_KEY"] == "k"
        assert set(provider.uploads) >= {
            "/work/rl-environment.tar.gz",
            "/work/rl-suite.tar.gz",
        }
        assert _call(trainer, "post", "/ping", sid).json() == {"status": "ok"}
        tools = _call(trainer, "get", "/task_tools", sid)
        prompt = _call(trainer, "get", "/prompt", sid)
        step = _call(
            trainer, "post", "/call", sid, {"name": "lookup_order", "input": {}}
        )
        end = _call(
            trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}}
        )
        assert (
            json.loads(_content(tools))["terminal_tool"]["name"] == "end_conversation"
        )
        assert json.loads(_content(prompt))[0]["type"] == "text"
        assert end.streaming and end["Content-Type"] == "text/event-stream"
        result = json.loads(dict(_events(_content(end)))["end"])
        assert result["output"]["finished"] is True
        assert result["output"]["reward"] == 1.0
        assert _content(step)
        assert _call(trainer, "post", "/delete", sid).json() == {"sid": sid}
        assert _call(trainer, "post", "/delete_session", sid).json() == {"sid": sid}
        rl_sessions.sweep_sessions()

        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.CLOSED
        assert session.sandbox_deleted_at is not None
        assert provider.deleted == ["sbx-0"]

    def test_only_the_tools_format_reaches_the_sandbox(self, trainer, lock, provider):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        provider.server.seen_queries.clear()
        listing = trainer.get(
            f"{BASE}/task_tools",
            {"format": "openai", "api_key": "leak"},
            HTTP_X_SESSION_ID=sid,
            HTTP_X_DEPLOYMENT=ENV,
        )
        assert listing.status_code == 200
        trainer.get(
            f"{BASE}/prompt",
            {"format": "openai"},
            HTTP_X_SESSION_ID=sid,
            HTTP_X_DEPLOYMENT=ENV,
        )
        assert provider.server.seen_queries == ["format=openai", ""]

    def test_env_prefixed_routes_work_too(self, trainer, lock, provider):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        response = _call(trainer, "get", f"/{ENV}/prompt", sid)
        assert response.status_code == 200
        assert _call(trainer, "get", "/other/prompt", sid).status_code == 404

    def test_the_api_key_never_reaches_the_sandbox(self, trainer, lock, provider):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        _call(trainer, "get", "/prompt", sid)
        _call(trainer, "post", "/call", sid, {"name": "lookup_order", "input": {}})
        api_key = trainer._credentials["HTTP_X_API_KEY"]
        for headers in provider.server.seen_headers:
            lowered = {name.lower(): value for name, value in headers.items()}
            assert "x-api-key" not in lowered and "x-secret-key" not in lowered
            assert api_key not in json.dumps(headers)
        # The sandbox's own session id goes upstream, never the trainer's.
        assert all(
            headers.get("X-Session-ID") != sid
            for headers in provider.server.seen_headers
        )

    def test_the_bearer_token_is_stored_encrypted(self, trainer, lock, provider):
        sid = _open(trainer)
        stored = RlSession.no_workspace_objects.get(id=sid)
        assert stored.sandbox_token.startswith("enc::")
        assert stored.bearer() not in stored.sandbox_token


class TestRepeatedCreate:
    """`/create` sent again for a session's episode (a proxy's replay, a retry after a lost
    answer) answers as the first did."""

    BODY = {"split": "train", "index": 0}

    def _task(self, sid):
        return RlSession.no_workspace_objects.get(id=sid).task

    def test_a_repeat_after_a_landed_create_is_the_same_200(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        first = _create(trainer, sid, self.BODY)
        again = _call(trainer, "post", "/create", sid, self.BODY)
        for response in (first, again):
            assert (response.status_code, response.json()) == (200, {"sid": sid})
        assert provider.server.paths.count("create") == 2
        assert self._task(sid) == rl_sessions.Playable.of(lock).train_tasks()[0]
        # The one episode plays on.
        assert _call(trainer, "get", "/prompt", sid).status_code == 200

    def test_a_repeat_records_the_task_a_lost_first_answer_never_did(
        self, trainer, lock, provider, monkeypatch
    ):
        relay, lost = rl_sessions.relay_buffered, []

        def lose_the_first_create(session, method, path, body, **kwargs):
            answer = relay(session, method, path, body, **kwargs)
            if path == "create" and not lost:
                lost.append(answer)
                return 504, b"", "text/plain"
            return answer

        monkeypatch.setattr(rl_sessions, "relay_buffered", lose_the_first_create)
        sid = _open(trainer)
        assert _create(trainer, sid, self.BODY).status_code == 504
        assert lost[0][0] == 200 and self._task(sid) == ""
        again = _call(trainer, "post", "/create", sid, self.BODY)
        assert (again.status_code, again.json()) == (200, {"sid": sid})
        assert self._task(sid) == rl_sessions.Playable.of(lock).train_tasks()[0]

    def test_a_retry_after_a_failed_create_creates_normally(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        _call(trainer, "post", "/create", sid, self.BODY)  # Boots the sandbox.
        provider.server.create_failures = [500]
        failed = _call(trainer, "post", "/create", sid, self.BODY)
        assert failed.status_code == 500 and self._task(sid) == ""
        assert provider.server.created is None
        retried = _call(trainer, "post", "/create", sid, self.BODY)
        assert (retried.status_code, retried.json()) == (200, {"sid": sid})
        assert provider.server.created == self.BODY
        assert self._task(sid) == rl_sessions.Playable.of(lock).train_tasks()[0]

    def test_a_second_episode_on_the_session_stays_refused(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        assert _create(trainer, sid, self.BODY).status_code == 200
        second = _call(trainer, "post", "/create", sid, {"split": "train", "index": 1})
        assert second.status_code == 400
        assert second.json() == {"detail": "Session already exists"}
        assert self._task(sid) == rl_sessions.Playable.of(lock).train_tasks()[0]

    def test_the_same_task_after_a_move_stays_refused(self, trainer, lock, provider):
        sid = _open(trainer)
        assert _create(trainer, sid, self.BODY).status_code == 200
        step = _call(
            trainer, "post", "/call", sid, {"name": "lookup_order", "input": {}}
        )
        assert step.status_code == 200 and _content(step)
        session = RlSession.no_workspace_objects.get(id=sid)
        assert len(session.moves) == 1 and session.finished_at is None
        again = _call(trainer, "post", "/create", sid, self.BODY)
        assert again.status_code == 400
        assert again.json() == {"detail": "Session already exists"}

    def test_the_same_task_after_the_episode_finished_stays_refused(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        assert _create(trainer, sid, self.BODY).status_code == 200
        RlSession.no_workspace_objects.filter(id=sid).update(finished_at=timezone.now())
        assert RlSession.no_workspace_objects.get(id=sid).moves == []
        again = _call(trainer, "post", "/create", sid, self.BODY)
        assert again.status_code == 400
        assert again.json() == {"detail": "Session already exists"}

    @pytest.mark.parametrize(
        "status, body",
        [
            (400, {"detail": "Invalid index"}),
            (409, {"detail": "Session already exists"}),
            (400, b"Session already exists"),
            (400, ["Session already exists"]),
        ],
    )
    def test_any_other_refusal_is_not_taken_for_a_repeat(
        self, trainer, lock, status, body
    ):
        session = RlSession(id=uuid.uuid4())
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        assert not rl_sessions.episode_already_created(
            session, status, content, {"index": 0}, rl_sessions.Playable.of(lock)
        )


class TestStarting:
    def test_episode_calls_answer_starting_until_the_sandbox_serves(
        self, trainer, lock, provider, monkeypatch
    ):
        started = []
        monkeypatch.setattr(rl_sessions, "_start_boot", started.append)
        sid = _open(trainer)
        first = _call(trainer, "post", "/create", sid, {"split": "train", "index": 0})
        again = _call(trainer, "post", "/create", sid, {"split": "train", "index": 0})
        for response in (first, again):
            assert response.status_code == 503
            assert response["X-Backend-State"] == "starting"
            assert response["Retry-After"] == "5"
        assert started == [uuid.UUID(sid)]  # Booted once, whatever the retries.
        assert _call(trainer, "post", "/ping", sid).status_code == 200
        assert _call(trainer, "get", "/prompt", sid).status_code == 503

    def test_a_failed_boot_is_recorded_and_its_sandbox_deleted(
        self, trainer, lock, provider, monkeypatch
    ):
        monkeypatch.setattr(
            rl_sessions.requests,
            "post",
            lambda url, **kw: _Response(
                400, {"detail": f"roster_mismatch: {SENTINEL}"}
            ),
        )
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": 0}
        )
        assert response.status_code == 410
        assert response.json()["error"] == "sandbox_serve_failed"
        assert SENTINEL not in response.content.decode()
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.FAILED
        assert provider.deleted == [session.provider_ref]


class TestRefusals:
    @pytest.mark.parametrize(
        "credentials", [None, "wrong:wrong", "only-an-api-key"], ids=str
    )
    def test_a_missing_or_bad_key_is_401(self, lock, credentials):
        client = _Client()
        if credentials:
            client.credentials(HTTP_X_API_KEY=credentials)
        response = client.get(f"{BASE}/list_environments")
        assert response.status_code == 401

    def test_a_browser_token_alone_is_not_a_trainer_key(self, lock, user):
        client = _Client()
        client.credentials(HTTP_AUTHORIZATION="Bearer not-a-trainer-key")
        assert client.get(f"{BASE}/list_environments").status_code == 401

    def test_another_organizations_session_is_404(self, trainer, lock, provider):
        sid = _open(trainer)
        other = _tenant()
        for method, path in (
            ("post", "/ping"),
            ("post", "/create"),
            ("get", "/prompt"),
            ("post", "/delete"),
            ("post", "/delete_session"),
        ):
            response = _call(other, method, path, sid, {"split": "train", "index": 0})
            assert response.status_code == 404, (path, response.content)
            assert response.json()["error"] == "session_not_found"
        assert RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.OPEN

    def test_another_organization_sees_no_environment(self, lock):
        other = _tenant()
        assert other.get(f"{BASE}/list_environments").json() == []
        response = other.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 404
        assert response.json()["error"] == "environment_not_found"

    def test_an_unknown_environment_is_404(self, trainer, lock):
        response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT="nope")
        assert response.status_code == 404
        assert response.json()["error"] == "environment_not_found"

    def test_an_unlocked_environment_is_410_and_says_so(self, trainer, lock):
        HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
            unlocked_at=timezone.now()
        )
        assert trainer.get(f"{BASE}/list_environments").json() == []
        response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 410
        assert response.json()["error"] == "environment_unlocked"

    def test_a_lock_of_an_authored_environment_is_404(self, trainer, lock):
        """Its versions index no release, so there is nothing a trainer's sandbox can serve."""
        lock.environment_version.hash_kind = HashKind.TREE_V1
        lock.environment_version.save(update_fields=["hash_kind"])
        response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 404


class TestTestSplitGate:
    def _test_key(self, lock):
        roster = rl_sessions.Playable.of(lock).roster
        return next(key for key, split in roster.items() if split == "test")

    def test_listing_test_tasks_is_refused(self, trainer, lock, provider):
        sid = _open(trainer)
        for response in (
            _call(trainer, "post", "/tasks", sid, {"split": "test"}),
            _call(trainer, "post", f"/{ENV}/tasks", sid, {"split": "test"}),
            trainer.post(
                f"{BASE}/tasks", {"split": "test"}, format="json", HTTP_X_DEPLOYMENT=ENV
            ),
        ):
            assert response.status_code == 403
            assert response.json()["error"] == "test_split_refused"

    def test_opening_the_test_split_is_refused(self, trainer, lock, provider):
        sid = _open(trainer)
        response = _call(trainer, "post", "/create", sid, {"split": "test", "index": 0})
        assert response.status_code == 403
        assert response.json()["error"] == "test_split_refused"
        assert provider.server is None  # Refused before any sandbox started.

    def test_a_test_task_handle_is_refused(self, trainer, lock, provider):
        sid = _open(trainer)
        response = _call(
            trainer, "post", "/create", sid, {"task_spec": self._test_key(lock)}
        )
        assert response.status_code == 403
        assert response.json()["error"] == "test_split_refused"

    def test_a_test_handle_cannot_ride_along_a_train_split(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        response = _call(
            trainer,
            "post",
            "/create",
            sid,
            {"task_spec": self._test_key(lock), "split": "train", "index": 0},
        )
        assert response.status_code == 403

    def test_an_unknown_handle_never_reaches_the_sandbox(self, trainer, lock, provider):
        sid = _open(trainer)
        response = _call(trainer, "post", "/create", sid, {"task_spec": "not-a-task"})
        assert response.status_code == 400
        assert provider.server is None

    def test_a_create_naming_no_split_is_refused(self, trainer, lock, provider):
        sid = _open(trainer)
        response = _call(trainer, "post", "/create", sid, {"index": 0})
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_split"

    def test_a_train_handle_opens(self, trainer, lock, provider):
        train = rl_sessions.Playable.of(lock).train_tasks()[0]
        sid = _open(trainer)
        assert _create(trainer, sid, {"task_spec": train}).status_code == 200


class TestExpiry:
    def test_an_expired_session_is_410(self, trainer, lock, provider):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        RlSession.no_workspace_objects.filter(id=sid).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        response = _call(trainer, "post", "/ping", sid)
        assert response.status_code == 410
        assert response.json()["error"] == "session_expired"
        assert _call(trainer, "get", "/prompt", sid).status_code == 410

    def test_a_call_moves_the_idle_deadline(self, trainer, lock, provider):
        sid = _open(trainer)
        RlSession.no_workspace_objects.filter(id=sid).update(
            expires_at=timezone.now() + timedelta(seconds=30)
        )
        _call(trainer, "post", "/ping", sid)
        remaining = (
            RlSession.no_workspace_objects.get(id=sid).expires_at - timezone.now()
        )
        assert remaining > timedelta(minutes=14)


class TestSweep:
    def _expired_session(self, trainer, provider):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        RlSession.no_workspace_objects.filter(id=sid).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        return sid

    def test_the_sweep_deletes_an_expired_sessions_sandbox(
        self, trainer, lock, provider
    ):
        sid = self._expired_session(trainer, provider)
        counts = rl_sessions.sweep_sessions()
        session = RlSession.no_workspace_objects.get(id=sid)
        assert counts["expired"] == 1 and counts["sandboxes_deleted"] == 1
        assert session.state == RlSession.State.EXPIRED
        assert session.sandbox_deleted_at is not None
        assert provider.deleted == [session.provider_ref]

    def test_a_provider_failure_keeps_the_outcome_and_retries(
        self, trainer, lock, provider
    ):
        sid = self._expired_session(trainer, provider)
        provider.fail_delete = True
        counts = rl_sessions.sweep_sessions()
        session = RlSession.no_workspace_objects.get(id=sid)
        assert counts == {
            "boot_timeouts": 0,
            "expired": 1,
            "cancelled_key_revoked": 0,
            "cancelled_unlocked": 0,
            "cancelled_environment_deleted": 0,
            "sandboxes_deleted": 0,
            "delete_failures": 1,
        }
        assert session.state == RlSession.State.EXPIRED
        assert session.ended_at is not None
        assert session.sandbox_deleted_at is None

        provider.fail_delete = False
        assert rl_sessions.sweep_sessions()["sandboxes_deleted"] == 1
        session.refresh_from_db()
        assert session.state == RlSession.State.EXPIRED

    def test_closing_leaves_the_sandbox_to_the_sweep(self, trainer, lock, provider):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        assert _call(trainer, "post", "/delete_session", sid).status_code == 200
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.CLOSED
        # The trainer's close never waits on the provider.
        assert (session.sandbox_deleted_at, provider.deleted) == (None, [])
        assert rl_sessions.sweep_sessions()["sandboxes_deleted"] == 1
        session.refresh_from_db()
        assert (session.state, session.sandbox_deleted_at is not None) == (
            RlSession.State.CLOSED,
            True,
        )

    def test_the_sweep_is_scheduled(self):
        from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

        [sweep] = [
            one for one in SIMULATE_SCHEDULES if one.schedule_id == "sweep-rl-sessions"
        ]
        assert (sweep.activity_name, sweep.interval_seconds, sweep.queue) == (
            "sweep_rl_sessions",
            60,
            "default",
        )


class TestBootLimits:
    def test_a_plan_without_calls_left_starts_no_sandbox(
        self, trainer, lock, provider, monkeypatch
    ):
        # Credits run out between opening the session and its first episode.
        sid = _open(trainer)
        monkeypatch.setattr(
            harness_usage,
            "check_harness_action",
            lambda organization_id, action: {
                "allowed": False,
                "reason": "Text call limit reached",
                "error_code": "FREE_TIER_LIMIT",
                "dimension": action,
            },
        )
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": 0}
        )
        assert response.status_code == 402
        assert provider.server is None
        assert RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.OPEN

    def test_two_sessions_changing_one_record_each_reach_only_their_own_world(
        self, trainer, lock, provider
    ):
        """Each session boots its own sandbox (its own world, seeded fresh by the release), and a
        session's calls reach only that sandbox, so two sessions writing the same record ID never
        see each other's write."""
        first, second = _open(trainer), _open(trainer)
        assert (
            _create(trainer, first, {"split": "train", "index": 0}).status_code == 200
        )
        assert (
            _create(trainer, second, {"split": "train", "index": 0}).status_code == 200
        )
        _content(
            _call(
                trainer,
                "post",
                "/call",
                first,
                {"name": "lookup_order", "input": {"order_id": "O1"}},
            )
        )
        _content(
            _call(
                trainer,
                "post",
                "/call",
                second,
                {"name": "lookup_order", "input": {"order_id": "O1"}},
            )
        )
        _content(
            _call(
                trainer,
                "post",
                "/call",
                first,
                {"name": "lookup_order", "input": {"order_id": "O1", "write": 1}},
            )
        )

        assert len(provider.sandboxes) == 2 and len(provider.servers) == 2
        one, two = provider.servers
        assert one.token != two.token
        assert [call["input"] for call in one.calls] == [
            {"order_id": "O1"},
            {"order_id": "O1", "write": 1},
        ]
        assert [call["input"] for call in two.calls] == [{"order_id": "O1"}]
        records = {
            str(row.id): row.provider_ref
            for row in RlSession.no_workspace_objects.filter(id__in=[first, second])
        }
        assert records[first] != records[second]

    def test_an_organization_holds_a_bounded_number_of_sandboxes(
        self, trainer, lock, provider, settings
    ):
        settings.RL_MAX_LIVE_SANDBOXES = 1
        first = _open(trainer)
        assert (
            _create(trainer, first, {"split": "train", "index": 0}).status_code == 200
        )
        second = _open(trainer)
        refused = _call(
            trainer, "post", "/create", second, {"split": "train", "index": 0}
        )
        assert refused.status_code == 429
        assert refused.json()["error"] == "rl_session_limit"
        assert len(provider.sandboxes) == 1
        _call(trainer, "post", "/delete_session", first)
        # Closed, but its sandbox stands until the sweep deletes it: the place stays held.
        again = _call(
            trainer, "post", "/create", second, {"split": "train", "index": 0}
        )
        assert (again.status_code, again.json()["error"]) == (429, "rl_session_limit")
        rl_sessions.sweep_sessions()
        assert (
            _create(trainer, second, {"split": "train", "index": 0}).status_code == 200
        )

    def test_closing_and_reopening_under_the_cap_is_not_held_up(
        self, trainer, lock, provider, settings
    ):
        settings.RL_MAX_LIVE_SANDBOXES = 2
        first = _open(trainer)
        assert (
            _create(trainer, first, {"split": "train", "index": 0}).status_code == 200
        )
        _call(trainer, "post", "/delete_session", first)
        second = _open(trainer)
        assert (
            _create(trainer, second, {"split": "train", "index": 0}).status_code == 200
        )

    def test_a_claim_counts_and_claims_under_its_organizations_lock(
        self, trainer, lock, provider, monkeypatch
    ):
        """Two first episodes at once cannot both see one place free: the count and the
        claim run while the organization's row is held."""
        order = []
        locked = rl_sessions._lock_organization_claims
        counted = rl_sessions._require_sandbox_capacity

        def lock_claims(organization_id):
            order.append("lock")
            locked(organization_id)

        def count(session):
            order.append("count")
            counted(session)

        monkeypatch.setattr(rl_sessions, "_lock_organization_claims", lock_claims)
        monkeypatch.setattr(rl_sessions, "_require_sandbox_capacity", count)
        sid = _open(trainer)

        with CaptureQueriesContext(connection) as queries:
            response = _create(trainer, sid, {"split": "train", "index": 0})

        assert response.status_code == 200, response.content
        assert order == ["lock", "count"]
        assert any(
            "FOR UPDATE" in query["sql"] and "accounts_organization" in query["sql"]
            for query in queries.captured_queries
        )

    def test_a_boot_that_cannot_be_scheduled_leaves_the_session_open(
        self, trainer, lock, provider, monkeypatch
    ):
        def unavailable(session_id):
            raise RuntimeError("temporal is down")

        monkeypatch.setattr(rl_sessions, "_start_boot", unavailable)
        sid = _open(trainer)
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": 0}
        )
        assert response.status_code == 503
        assert response.json()["error"] == "sandbox_start_unavailable"
        session = RlSession.no_workspace_objects.get(id=sid)
        assert (session.state, session.boot_started_at) == (RlSession.State.OPEN, None)
        # The trainer's retry boots it.
        monkeypatch.setattr(rl_sessions, "_start_boot", rl_sessions.boot)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200

    def _starting(self, trainer, monkeypatch, *, booted_ago):
        monkeypatch.setattr(rl_sessions, "_start_boot", lambda session_id: None)
        sid = _open(trainer)
        _call(trainer, "post", "/create", sid, {"split": "train", "index": 0})
        RlSession.no_workspace_objects.filter(id=sid).update(
            boot_started_at=timezone.now() - booted_ago
        )
        return sid

    def test_polls_never_keep_a_lost_boot_starting(
        self, trainer, lock, provider, monkeypatch
    ):
        limit = timedelta(seconds=rl_sessions.BOOT_SECONDS)
        sid = self._starting(
            trainer, monkeypatch, booted_ago=limit - timedelta(seconds=60)
        )
        assert _call(trainer, "post", "/ping", sid).status_code == 200
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.expires_at <= session.boot_started_at + limit

        RlSession.no_workspace_objects.filter(id=sid).update(
            boot_started_at=timezone.now() - limit - timedelta(seconds=1),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        response = _call(trainer, "post", "/ping", sid)
        assert response.status_code == 410
        assert response.json()["error"] == "sandbox_start_timed_out"
        assert (
            RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.FAILED
        )

    def test_the_sweep_fails_a_boot_that_outran_its_limit(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = self._starting(
            trainer,
            monkeypatch,
            booted_ago=timedelta(seconds=rl_sessions.BOOT_SECONDS + 1),
        )
        assert rl_sessions.sweep_sessions()["boot_timeouts"] == 1
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.FAILED
        assert session.failure["code"] == "sandbox_start_timed_out"


class TestBuiltEnvironments:
    """Path A over an environment built from the user's agent: the lock's authoring archive and
    its agent's source go to the sandbox, which serves them as a built bundle."""

    AUTHORING, SOURCE = b"authoring archive", b"source archive"

    @pytest.fixture
    def built(self, lock, monkeypatch, storage):
        from django.core.cache import cache

        from simulate.services import hosted_harness_gateway, rl_built

        cache.clear()
        # The pair's archive is stored, as a build keeps it.
        storage.objects[self.pair_key(lock.environment)] = self.AUTHORING
        self.manifest = {"runtime": {"kind": "process"}}
        monkeypatch.setattr(
            rl_built.archives,
            "stream_members",
            lambda key, paths, max_size: {
                rl_built.SEALED_MANIFEST: json.dumps(self.manifest).encode()
            },
        )
        monkeypatch.setattr(
            hosted_harness_gateway,
            "acquire_source_archive",
            lambda *args, **kwargs: (self.SOURCE, ""),
        )
        # An agent of a built environment with no secret configured; a test of secrets sets one.
        job = lock.environment
        agent = {**(job.payload.get("agent") or {}), "secret_refs": {}}
        job.payload = {**job.payload, "agent": agent}
        job.save(update_fields=["payload", "updated_at"])
        return self.keep(authored(lock, ENV))

    @staticmethod
    def pair_key(job):
        """Where a build keeps a pair's archive: under the job's own authoring prefix, the only
        place a kept pair is read from."""
        return f"harness-authoring/{job.organization_id}/{job.id}/pair.tar.gz"

    @classmethod
    def keep(cls, built, **entry):
        """Record the lock's pair the way a build keeps its default pair."""
        pair = f"{built.environment_version_id}:{built.suite_version_id}"
        job = built.environment
        payload = dict(job.payload)
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "default_pairs": {
                pair: {
                    "key": cls.pair_key(job),
                    "sealed": True,
                    "revision": "r",
                    **entry,
                }
            },
        }
        job.payload = payload
        job.save(update_fields=["payload", "updated_at"])
        return HarnessLockedVersion.no_workspace_objects.get(id=built.id)

    def test_a_built_environment_is_listed_and_its_train_tasks_offered(
        self, trainer, built, provider
    ):
        built = authored(built, "packaged chat")
        assert trainer.get(f"{BASE}/list_environments").json() == ["packaged chat"]
        sid = trainer.post(
            f"{BASE}/create_session", HTTP_X_DEPLOYMENT="packaged chat", **STREAM
        )
        sid = dict(_events(_content(sid)))["task_id"]
        headers = {"HTTP_X_SESSION_ID": sid, "HTTP_X_DEPLOYMENT": "packaged chat"}
        splits = trainer.get(f"{BASE}/splits", **headers)
        tasks = trainer.post(
            f"{BASE}/tasks", {"split": "train"}, format="json", **headers
        )
        refused = trainer.post(
            f"{BASE}/tasks", {"split": "test"}, format="json", **headers
        )
        assert splits.json() == [{"name": "train", "type": "train"}]
        assert tasks.json() == {
            "tasks": rl_sessions.Playable.of(built).train_tasks(),
            "env_name": "packaged chat",
        }
        assert refused.status_code == 403
        assert provider.server is None  # Discovery starts no sandbox.

    def test_the_sandbox_gets_the_authoring_tree_and_the_agents_source(
        self, trainer, built, provider
    ):
        sid = _open(trainer)
        response = _create(trainer, sid, {"split": "train", "index": 0})
        assert response.status_code == 200, response.content
        roster = rl_sessions.Playable.of(built).roster
        assert provider.server.served == {
            "environment": ENV,
            "bundle_root": rl_sessions.BUNDLE_ROOT,
            "roster": dict(roster),
            "lanes": 1,
        }
        assert provider.uploads["/work/rl-authoring.tar.gz"] == self.AUTHORING
        assert provider.uploads["/work/rl-source.tar.gz"] == self.SOURCE
        [staging] = [c for c in provider.commands if "rl-authoring" in c]
        # Both unpack at the bundle root, which holds environment-bundle/, scenarios/ and
        # (from the source archive's own root) source/.
        for part in ("authoring", "source"):
            assert (
                f"tar -xzf /work/rl-{part}.tar.gz -C {rl_sessions.BUNDLE_ROOT}/ "
                in staging
            )
        assert "/work/rl-environment.tar.gz" not in provider.uploads

    def test_an_index_names_the_task_the_trainer_was_offered(
        self, trainer, built, provider
    ):
        train = rl_sessions.Playable.of(built).train_tasks()
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 2}).status_code == 200
        # The built sandbox serves fewer tasks than the lock lists, so it is told the handle.
        assert provider.server.created == {"task_spec": train[2]}

    @pytest.mark.parametrize("index", [-1, 14, "0", 1.5, True, None])
    def test_an_index_outside_the_train_list_is_refused(
        self, trainer, built, provider, index
    ):
        sid = _open(trainer)
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": index}
        )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_index"
        assert provider.server is None

    def test_the_test_split_stays_held_out(self, trainer, built, provider):
        test = next(
            k for k, v in rl_sessions.Playable.of(built).roster.items() if v == "test"
        )
        sid = _open(trainer)
        for body in ({"split": "test", "index": 0}, {"task_spec": test}):
            response = _call(trainer, "post", "/create", sid, body)
            assert response.status_code == 403
        assert provider.server is None

    def test_closing_and_expiry_free_the_sandbox_and_its_lanes(
        self, trainer, built, provider
    ):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        assert _call(trainer, "post", "/delete", sid).status_code == 200
        assert "delete" in provider.server.paths  # ALK gives the lane back
        RlSession.no_workspace_objects.filter(id=sid).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        # The sandbox, with every lane in it, goes with the expired session.
        assert rl_sessions.sweep_sessions()["sandboxes_deleted"] == 1
        assert provider.deleted == [
            RlSession.no_workspace_objects.get(id=sid).provider_ref
        ]

    @pytest.mark.parametrize(
        "case",
        [
            "unsealed",
            "no_kept_pair",
            "archive_evicted",
            "kept_for_another_agent",
            "bundle_object_missing",
            "bundle_not_a_tarball",
            "manifest_without_runtime",
        ],
    )
    def test_a_lock_without_a_sealed_bundle_is_refused(
        self, trainer, built, provider, monkeypatch, storage, case
    ):
        from simulate.services import rl_built

        def stream_raises(exc):
            def stream(*args):
                raise exc

            monkeypatch.setattr(rl_built.archives, "stream_members", stream)

        if case == "unsealed":
            self.keep(built, sealed=False)
        elif case == "no_kept_pair":
            job = built.environment
            job.payload = {**job.payload, "metadata": {}}
            job.save(update_fields=["payload", "updated_at"])
        elif case == "archive_evicted":
            storage.objects.pop(self.pair_key(built.environment))
        elif case == "kept_for_another_agent":
            # The environment's agent is not the one the kept bundle was sealed for.
            self.keep(built, agent_version_id=str(uuid.uuid4()))
        elif case == "bundle_object_missing":
            stream_raises(S3Error(None, "NoSuchKey", "gone", "k", "request", "host"))
        elif case == "bundle_not_a_tarball":
            stream_raises(tarfile.ReadError("not a gzip file"))
        else:
            self.manifest.clear()
        assert trainer.get(f"{BASE}/list_environments").json() == []
        response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 409
        assert response.json()["error"] == "environment_not_built"

    @pytest.mark.parametrize(
        "outage",
        [
            S3Error(None, "SlowDown", "slow down", "k", "request", "host"),
            ConnectionError("storage refused the connection"),
        ],
    )
    @pytest.mark.parametrize("where", ["bundle_manifest", "pair_stat"])
    def test_a_storage_outage_is_retryable_and_the_environment_stays_listed(
        self, trainer, built, provider, monkeypatch, outage, where
    ):
        from simulate.services import rl_built

        def down(*args):
            raise outage

        name = "stream_members" if where == "bundle_manifest" else "archive_exists"
        working = getattr(rl_built.archives, name)
        monkeypatch.setattr(rl_built.archives, name, down)
        assert trainer.get(f"{BASE}/list_environments").json() == [ENV]
        response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 503
        assert response.json()["error"] == "environment_unavailable"
        assert response.json()["retryable"] is True
        # The outage is not remembered against the bundle: it plays once storage answers.
        monkeypatch.setattr(rl_built.archives, name, working)
        assert (
            trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV).status_code
            == 200
        )

    def test_a_compose_bundle_is_refused(self, trainer, built, provider):
        self.manifest["runtime"]["kind"] = "compose"
        assert trainer.get(f"{BASE}/list_environments").json() == []
        response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 422
        assert response.json()["error"] == "environment_compose_unsupported"

    def test_another_organization_cannot_play_it(self, built):
        other = _tenant()
        assert other.get(f"{BASE}/list_environments").json() == []
        response = other.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 404

    def test_another_workspaces_key_cannot_play_it(self, built, user, workspace):
        other = Workspace.objects.create(
            name="Second Workspace",
            organization=workspace.organization,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=other,
            defaults={
                "role": "Workspace Owner",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": OrganizationMembership.no_workspace_objects.get(
                    user=user, organization=workspace.organization
                ),
            },
        )
        neighbour = trainer_client(user, other, "rl_trainer")
        assert neighbour.get(f"{BASE}/list_environments").json() == []
        response = neighbour.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert response.status_code == 404

    def _twin(self, user, workspace, storage, name):
        """A second environment of the caller's, built and locked, bearing ``name``."""
        twin = _environment(user, workspace, storage, key="twin")
        _suite(twin, _scenarios(20))
        lock_version(
            twin,
            environment_version_id=twin.environment_version_id,
            suite_version_id=twin.suite_version_id,
            user=user,
        )
        storage.objects[self.pair_key(twin)] = self.AUTHORING
        return self.keep(
            authored(
                HarnessLockedVersion.no_workspace_objects.get(environment=twin), name
            )
        )

    @pytest.mark.parametrize("twin_playable", [True, False])
    def test_a_name_two_built_environments_share_is_refused_never_resolved_to_either(
        self, trainer, built, provider, user, workspace, storage, twin_playable
    ):
        built = authored(built, "support")
        twin = self._twin(user, workspace, storage, "support")
        if not twin_playable:
            # Its newest lock cannot be played, and the older environment's must not stand in.
            job = twin.environment
            job.payload = {**job.payload, "metadata": {}}
            job.save(update_fields=["payload", "updated_at"])
        headers = {"HTTP_X_DEPLOYMENT": "support"}
        listed = trainer.get(f"{BASE}/list_environments").json()
        refused = [
            trainer.post(f"{BASE}/create_session", **headers, **STREAM),
            trainer.post(f"{BASE}/tasks", {"split": "train"}, format="json", **headers),
            trainer.get(f"{BASE}/splits", **headers),
        ]
        # Listed once, and refused when used: the trainer is told to rename, not misrouted.
        assert listed == ["support"]
        for response in refused:
            assert (response.status_code, response.json()["error"]) == (
                409,
                "environment_ambiguous",
            )
        assert not RlSession.no_workspace_objects.exists()
        twin.environment.name = "support (copy)"
        twin.environment.save(update_fields=["name", "updated_at"])
        sid = _open(trainer, "support")
        assert RlSession.no_workspace_objects.get(id=sid).locked_version_id == built.id

    def test_a_pair_that_left_the_kept_pairs_is_served_from_the_cached_bundle(
        self, trainer, built, provider, monkeypatch, storage
    ):
        from simulate.services.harness_versioning import archives, versions

        for version in (built.environment_version, built.suite_version):
            storage.objects.setdefault(
                version.archive_object_key,
                archives.pack_archive({"scenarios.json": b"[]"}),
            )
        job = built.environment
        job.payload = {**job.payload, "metadata": {}}
        job.save(update_fields=["payload", "updated_at"])
        monkeypatch.setattr(
            versions,
            "_cached_sealed",
            lambda *args, **_kwargs: (
                {"environment-bundle/manifest.json": b"{}"},
                "bundles/k",
            ),
        )
        assert trainer.get(f"{BASE}/list_environments").json() == [ENV]
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        served = provider.uploads["/work/rl-authoring.tar.gz"]
        assert served != self.AUTHORING
        assert (
            archives.read_archive(served)["environment-bundle/manifest.json"] == b"{}"
        )

    def test_a_pair_evicted_between_open_and_boot_fails_the_session_as_not_built(
        self, trainer, built, provider
    ):
        sid = _open(trainer)
        job = built.environment
        job.payload = {**job.payload, "metadata": {}}
        job.save(update_fields=["payload", "updated_at"])
        _create(trainer, sid, {"split": "train", "index": 0})
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.FAILED
        assert session.failure["code"] == "environment_not_built"
        later = _call(trainer, "post", "/create", sid, {"split": "train", "index": 0})
        assert (later.status_code, later.json()["error"]) == (
            410,
            "environment_not_built",
        )
        assert provider.sandboxes == {}  # nothing was started for it

    def test_tasks_a_sandbox_cannot_serve_are_not_offered_once_it_has_said_so(
        self, trainer, built, provider
    ):
        train = rl_sessions.Playable.of(built).train_tasks()
        unserved = train[0]
        reason = "its reference solution plays a tool no lane runs"
        provider.unserved = {unserved: reason}
        sid = _open(trainer)
        # Until a sandbox has served the lock nothing is known to be unserved.
        assert (
            _call(trainer, "post", "/tasks", sid, {"split": "train"}).json()["tasks"]
            == train
        )
        assert _create(trainer, sid, {"task_spec": train[1]}).status_code == 200
        offered = _call(trainer, "post", "/tasks", sid, {"split": "train"}).json()
        assert offered["tasks"] == train[1:]
        # The next session, and a call that names the environment, see it too.
        later = trainer.post(
            f"{BASE}/tasks", {"split": "train"}, format="json", HTTP_X_DEPLOYMENT=ENV
        )
        assert later.json()["tasks"] == train[1:]
        second = _open(trainer)
        refused = _call(trainer, "post", "/create", second, {"task_spec": unserved})
        assert (refused.status_code, refused.json()["error"]) == (
            409,
            "task_unservable",
        )
        assert reason in refused.json()["message"]
        # An index counts the tasks that are offered.
        assert (
            _create(trainer, second, {"split": "train", "index": 0}).status_code == 200
        )
        assert provider.server.created == {"task_spec": train[1]}

    def test_the_answer_is_remembered_for_the_bundle_that_gave_it(
        self, trainer, built, provider, monkeypatch
    ):
        from simulate.services import rl_built

        train = rl_sessions.Playable.of(built).train_tasks()
        provider.unserved = {train[0]: "no lane runs its tool"}
        _create(trainer, _open(trainer), {"task_spec": train[1]})
        assert rl_sessions.Playable.of(built).train_tasks() == train[1:]
        # The agent runs another sealed bundle for the same lock: that answer is not its own.
        monkeypatch.setattr(
            rl_built,
            "_agent_runtime",
            lambda job, **_kwargs: SimpleNamespace(),
        )
        monkeypatch.setattr(
            rl_built.assembly, "bundle_key", lambda *args: "another-bundle"
        )
        assert rl_sessions.Playable.of(built).train_tasks() == train

    VALUE = "sk-agent-SENTINEL-91c2"

    @pytest.fixture
    def with_secret(self, built):
        """The environment's agent configured with a stored model key."""
        from simulate.models import HostedHarnessSecret

        HostedHarnessSecret.no_workspace_objects.create(
            organization=built.environment.organization,
            name="agent-model-key",
            encrypted_value=self.VALUE,
        )
        job = built.environment
        job.payload = {
            **job.payload,
            "agent": {
                "connector": "auto",
                "config": {},
                "secret_refs": {
                    "MODEL_API_KEY": {
                        "manager": "platform-vault",
                        "key": "agent-model-key",
                        "purpose": "target_provider",
                    }
                },
            },
        }
        job.save(update_fields=["payload", "updated_at"])
        return job

    def test_the_agents_secrets_ride_the_serve_as_a_hosted_run_resolves_them(
        self, trainer, with_secret, provider
    ):
        from simulate.services.hosted_harness_gateway import PlatformSecretResolver

        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        hosted = PlatformSecretResolver().resolve(with_secret)
        assert hosted == {"MODEL_API_KEY": self.VALUE}
        assert provider.server.served["secrets"] == {
            "MODEL_API_KEY": {"purpose": "target_provider", "value": self.VALUE}
        }

    def test_a_serve_refusal_that_quotes_the_request_is_not_logged_with_its_secrets(
        self, trainer, with_secret, provider
    ):
        provider.serve_refusal = lambda request: request
        with capture_logs() as logs:
            sid = _open(trainer)
            _create(trainer, sid, {"split": "train", "index": 0})
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.failure["code"] == "sandbox_serve_failed"
        assert "secrets" in provider.server.served
        assert self.VALUE not in repr(logs)
        # Redacted, not withheld: the operator still reads what the sandbox refused.
        (refused,) = [entry for entry in logs if entry["event"] == "rl_serve_refused"]
        assert refused["status"] == 422 and "[REDACTED]" in refused["detail"]

    def test_an_operator_reads_why_the_lanes_did_not_start_with_secrets_present(
        self, trainer, with_secret, provider
    ):
        provider.serve_refusal = lambda request: (
            "the runtime lanes could not be started: build/build_failed (agent): "
            + "x" * 3000
            + "ModuleNotFoundError: No module named 'openhands.tools'"
        )
        with capture_logs() as logs:
            sid = _open(trainer)
            response = _create(trainer, sid, {"split": "train", "index": 0})
        (refused,) = [entry for entry in logs if entry["event"] == "rl_serve_refused"]
        assert "build/build_failed (agent)" in refused["detail"]
        assert "No module named 'openhands.tools'" in refused["detail"]
        # The trainer gets the public code only: a sandbox's detail may quote hidden checks.
        assert "build_failed" not in response.content.decode()

    def test_an_agent_without_secrets_sends_the_field_to_no_one(
        self, trainer, built, provider
    ):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        assert "secrets" not in provider.server.served


class TestPing:
    """The stock client pings every ten seconds; the sandbox expires an idle session too, and a
    ping is the activity that keeps it."""

    def test_a_ping_reaches_the_sandbox_once_it_serves(self, trainer, lock, provider):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        assert _call(trainer, "post", "/ping", sid).json() == {"status": "ok"}
        assert provider.server.paths[-1] == "ping"

    def test_a_ping_before_the_sandbox_serves_starts_none(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        assert _call(trainer, "post", "/ping", sid).json() == {"status": "ok"}
        assert provider.server is None

    def test_a_ping_the_sandbox_refuses_is_relayed_as_it_came(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        provider.server.sessions.clear()  # the sandbox no longer knows the session
        response = _call(trainer, "post", "/ping", sid)
        assert response.status_code == 404

    def test_a_ping_to_a_lost_sandbox_ends_the_session(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})

        def down(method, url, **kw):
            raise requests.ConnectionError("connection refused")

        monkeypatch.setattr(rl_sessions.requests, "request", down)
        provider.sandboxes.clear()
        lost = _call(trainer, "post", "/ping", sid)
        assert (lost.status_code, lost.json()["error"]) == (410, "sandbox_lost")
        assert (
            RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.FAILED
        )


class TestRelayBounds:
    def test_only_the_vetted_create_fields_reach_the_sandbox(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        body = {"split": "train", "index": 0, "smuggled": SENTINEL}
        assert _create(trainer, sid, body).status_code == 200
        assert provider.server.created == {"split": "train", "index": 0}

    def test_an_oversized_create_answer_is_502(
        self, trainer, lock, provider, monkeypatch
    ):
        monkeypatch.setattr(rl_sessions, "MAX_RESPONSE_BYTES", 5)
        sid = _open(trainer)
        response = _create(trainer, sid, {"split": "train", "index": 0})
        assert response.status_code == 502
        assert response.json()["error"] == "response_too_large"

    def test_an_oversized_answer_is_502(self, trainer, lock, provider, monkeypatch):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        monkeypatch.setattr(rl_sessions, "MAX_RESPONSE_BYTES", 5)
        response = _call(trainer, "get", "/prompt", sid)
        assert response.status_code == 502
        assert response.json()["error"] == "response_too_large"

    def test_an_oversized_stream_ends_in_an_error_event(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        monkeypatch.setattr(rl_sessions, "MAX_RESPONSE_BYTES", 20)
        response = _call(
            trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}}
        )
        events = _events(_content(response))
        assert events[-1] == ("error", "response_too_large")
        assert "end" not in dict(events)


def test_a_key_pair_with_a_nul_byte_is_refused_not_a_server_error(lock):
    """Postgres refuses a NUL in a query, so the key check refuses it first."""
    client = _Client()
    client.credentials(HTTP_X_API_KEY="key:sec\x00ret")
    response = client.get(f"{BASE}/list_environments")
    assert response.status_code in (401, 403)


class TestStockClientHeaders:
    """A trainer asks for an event stream; the front door answers in the protocol's own bytes."""

    def test_a_streamed_tool_call_is_answered(self, trainer, lock, provider):
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        response = trainer.post(
            f"{BASE}/call",
            {"name": "end_conversation", "input": {}},
            format="json",
            HTTP_X_SESSION_ID=sid,
            HTTP_X_DEPLOYMENT=ENV,
            **STREAM,
        )
        assert response.status_code == 200
        assert dict(_events(_content(response)))["end"]

    def test_a_refusal_to_a_stream_request_is_its_error_not_a_406(self, trainer, lock):
        response = trainer.post(
            f"{BASE}/create_session", HTTP_X_DEPLOYMENT="no-such-environment", **STREAM
        )
        assert (response.status_code, response.json()["error"]) == (
            404,
            "environment_not_found",
        )


class TestProviderLookups:
    def test_relayed_calls_reuse_the_sandboxs_address(
        self, trainer, lock, provider, monkeypatch
    ):
        """At 20 sessions, a provider lookup per relayed call hit E2B's control-plane limits."""
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        real, lookups = provider.get, []

        def counted(sandbox_id, *, request_timeout=None):
            lookups.append(sandbox_id)
            return real(sandbox_id, request_timeout=request_timeout)

        monkeypatch.setattr(provider, "get", counted)
        for _ in range(3):
            assert _call(trainer, "get", "/prompt", sid).status_code == 200
        assert len(lookups) <= 1


class TestSandboxLost:
    """RL plan, decision 11: no cross-worker recovery; a lost sandbox ends the episode."""

    def _ready(self, trainer):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        return sid

    def _calls_fail(self, monkeypatch):
        def down(method, url, **kw):
            raise requests.ConnectionError("connection refused")

        monkeypatch.setattr(rl_sessions.requests, "request", down)

    @pytest.mark.parametrize("how", ["provider_has_none", "health_check_errors"])
    def test_a_sandbox_that_is_gone_ends_the_session_with_no_reward(
        self, trainer, lock, provider, monkeypatch, how
    ):
        sid = self._ready(trainer)
        self._calls_fail(monkeypatch)
        if how == "provider_has_none":
            provider.sandboxes.clear()
        else:
            monkeypatch.setattr(
                rl_sessions.requests, "get", lambda url, **kw: _Response(502, {})
            )
        lost = _call(trainer, "get", "/prompt", sid)
        assert (lost.status_code, lost.json()["error"]) == (410, "sandbox_lost")
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.FAILED
        later = _call(trainer, "get", "/prompt", sid)
        assert (later.status_code, later.json()["error"]) == (410, "sandbox_lost")

    def test_a_dead_sandbox_behind_a_known_address_ends_the_session(
        self, trainer, lock, provider, monkeypatch
    ):
        """The provider's edge answers a dead sandbox with a 502, not a dropped connection."""
        sid = self._ready(trainer)
        monkeypatch.setattr(
            rl_sessions.requests, "request", lambda *a, **kw: _Response(502, b"edge")
        )
        provider.sandboxes.clear()
        lost = _call(trainer, "get", "/prompt", sid)
        assert (lost.status_code, lost.json()["error"]) == (410, "sandbox_lost")
        assert (
            RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.FAILED
        )

    def test_a_live_sandboxs_own_502_is_relayed_as_it_came(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = self._ready(trainer)
        monkeypatch.setattr(
            rl_sessions.requests,
            "request",
            lambda *a, **kw: _Response(502, {"detail": "its own"}),
        )
        response = _call(trainer, "get", "/prompt", sid)
        assert (response.status_code, json.loads(_content(response))) == (
            502,
            {"detail": "its own"},
        )
        assert RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.READY

    @pytest.mark.parametrize("how", ["provider_api_fails", "health_check_unreachable"])
    def test_an_uncertain_answer_is_retryable_and_keeps_the_session(
        self, trainer, lock, provider, monkeypatch, how
    ):
        """A provider API outage or a network blip must not end every running session."""
        sid = self._ready(trainer)
        self._calls_fail(monkeypatch)
        if how == "provider_api_fails":

            def down(sandbox_id, *, request_timeout=None):
                raise RuntimeError("rate limited")

            monkeypatch.setattr(provider, "get", down)
        else:
            monkeypatch.setattr(
                rl_sessions.requests,
                "get",
                lambda url, **kw: (_ for _ in ()).throw(requests.ConnectionError("x")),
            )
        blip = _call(trainer, "get", "/prompt", sid)
        assert (blip.status_code, blip.json()["error"]) == (502, "sandbox_unavailable")
        assert RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.READY

    def test_a_blip_to_a_live_sandbox_is_retryable_and_keeps_the_session(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = self._ready(trainer)
        self._calls_fail(monkeypatch)
        blip = _call(trainer, "get", "/prompt", sid)
        assert (blip.status_code, blip.json()["error"]) == (502, "sandbox_unavailable")
        assert RlSession.no_workspace_objects.get(id=sid).state == RlSession.State.READY


class TestKillSwitch:
    """RL plan, T46: a kill switch for new admissions, and a drain for running sessions."""

    @pytest.mark.parametrize(
        ("value", "open_"),
        [("", True), ("true", True), ("false", False), ("off", False)],
    )
    def test_the_switch_reads_true_or_false(self, monkeypatch, value, open_):
        from tfc.settings import settings as tfc_settings

        monkeypatch.setenv("RL_ADMISSIONS_OPEN", value)
        assert tfc_settings._rl_admissions_open() is open_

    def test_an_unreadable_switch_refuses_to_start(self, monkeypatch):
        from django.core.exceptions import ImproperlyConfigured

        from tfc.settings import settings as tfc_settings

        monkeypatch.setenv("RL_ADMISSIONS_OPEN", "closed")
        with pytest.raises(ImproperlyConfigured):
            tfc_settings._rl_admissions_open()

    @pytest.mark.parametrize(("value", "cap"), [("", 20), ("5", 5), (" 40 ", 40)])
    def test_the_sandbox_cap_reads_a_positive_whole_number(
        self, monkeypatch, value, cap
    ):
        from tfc.settings import settings as tfc_settings

        monkeypatch.setenv("RL_MAX_LIVE_SANDBOXES", value)
        assert tfc_settings._rl_max_live_sandboxes() == cap

    @pytest.mark.parametrize("value", ["0", "-3", "twenty", "2.5"])
    def test_a_cap_that_is_not_a_positive_whole_number_refuses_to_start(
        self, monkeypatch, value
    ):
        from django.core.exceptions import ImproperlyConfigured

        from tfc.settings import settings as tfc_settings

        monkeypatch.setenv("RL_MAX_LIVE_SANDBOXES", value)
        with pytest.raises(ImproperlyConfigured, match="RL_MAX_LIVE_SANDBOXES"):
            tfc_settings._rl_max_live_sandboxes()

    def test_closed_admissions_refuse_new_sessions_and_first_episodes_but_running_ones_finish(
        self, trainer, lock, provider, settings
    ):
        running = _open(trainer)
        assert (
            _create(trainer, running, {"split": "train", "index": 0}).status_code == 200
        )
        waiting = _open(trainer)  # opened, but no sandbox yet

        settings.RL_ADMISSIONS_OPEN = False

        refused = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert (refused.status_code, refused.json()["error"]) == (
            503,
            "rl_admissions_closed",
        )
        first = _call(
            trainer, "post", "/create", waiting, {"split": "train", "index": 0}
        )
        assert (first.status_code, first.json()["error"]) == (
            503,
            "rl_admissions_closed",
        )
        assert _call(trainer, "get", "/prompt", running).status_code == 200


class TestWorkspaceScope:
    def test_another_workspaces_session_is_404(
        self, trainer, lock, provider, user, workspace
    ):
        sid = _open(trainer)
        other = Workspace.objects.create(
            name="Second Workspace",
            organization=workspace.organization,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=other,
            defaults={
                "role": "Workspace Owner",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": OrganizationMembership.no_workspace_objects.get(
                    user=user, organization=workspace.organization
                ),
            },
        )
        key = _key(workspace.organization, other, user)
        neighbour = _Client()
        neighbour.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
        response = neighbour.post(f"{BASE}/ping", HTTP_X_SESSION_ID=sid)
        assert response.status_code == 404
        assert response.json()["error"] == "session_not_found"
        assert _call(trainer, "post", "/ping", sid).status_code == 200


def test_no_response_carries_the_private_sentinel(trainer, lock, provider):
    other = _tenant()
    responses = [trainer.get(f"{BASE}/list_environments")]
    sid = _open(trainer)
    responses += [
        _call(trainer, "get", "/splits", sid),
        _call(trainer, "post", "/tasks", sid, {"split": "train"}),
        _call(trainer, "post", "/tasks", sid, {"split": "test"}),
        _call(trainer, "post", "/create", sid, {"split": "test", "index": 0}),
        _call(trainer, "post", "/create", sid, {"task_spec": "nope"}),
        _create(trainer, sid, {"split": "train", "index": 0}),
        _call(trainer, "get", "/prompt", sid),
        _call(trainer, "get", "/task_tools", sid),
        _call(trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}}),
        _call(other, "post", "/ping", sid),
        _call(trainer, "post", "/delete", sid),
        _call(trainer, "post", "/delete_session", sid),
        _call(trainer, "post", "/ping", sid),
    ]
    # The sandbox was given the staged scenario data; no response hands it back.
    assert SENTINEL.encode() in provider.uploads["/work/rl-suite.tar.gz"]
    assert SENTINEL.encode() not in _seen(*responses)


class TestBootRetry:
    """A sandbox whose server never answers in time is deleted and booted once more. A
    second timeout fails the session, and a refusal to serve is never retried."""

    def _time_out(self, monkeypatch, times):
        waited = rl_sessions._wait_until_up
        left = [times]

        def wait(preview):
            if left[0]:
                left[0] -= 1
                raise rl_sessions._BootTimedOut(
                    "sandbox_not_ready", "never answered", status_code=503
                )
            return waited(preview)

        monkeypatch.setattr(rl_sessions, "_wait_until_up", wait)

    def _boot(self, trainer):
        sid = _open(trainer)
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": 0}
        )
        return sid, response

    def test_a_timeout_deletes_that_sandbox_then_boots_one_more(
        self, trainer, lock, provider, monkeypatch
    ):
        self._time_out(monkeypatch, 1)

        sid, _response = self._boot(trainer)

        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.state == RlSession.State.READY
        assert provider.deleted == ["sbx-0"]
        assert (session.provider_ref, list(provider.sandboxes)) == ("sbx-1", ["sbx-1"])
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200

    def test_a_second_timeout_fails_the_session_and_leaves_no_sandbox(
        self, trainer, lock, provider, monkeypatch
    ):
        monkeypatch.setattr(rl_sessions.time, "sleep", lambda _s: None)
        self._time_out(
            monkeypatch, 1 + len(rl_sessions._TRANSIENT_BOOT_BACKOFF_SECONDS)
        )

        sid, _response = self._boot(trainer)

        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.failure is not None
        assert (session.state, session.failure["code"]) == (
            RlSession.State.FAILED,
            "sandbox_not_ready",
        )
        assert provider.deleted == [
            f"sbx-{i}"
            for i in range(1 + len(rl_sessions._TRANSIENT_BOOT_BACKOFF_SECONDS))
        ]
        assert provider.sandboxes == {}

    def test_a_refusal_to_serve_is_not_retried(
        self, trainer, lock, provider, monkeypatch
    ):
        handle = FakeSandbox.handle

        def refuse_serve(self, method, url, headers, body):
            if url.removeprefix(FakeSandbox.URL + "/").startswith("rl/serve"):
                return _Response(409, {"detail": "already serving"})
            return handle(self, method, url, headers, body)

        monkeypatch.setattr(FakeSandbox, "handle", refuse_serve)

        sid, _response = self._boot(trainer)

        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.failure is not None
        assert (session.state, session.failure["code"]) == (
            RlSession.State.FAILED,
            "sandbox_serve_failed",
        )
        assert len(provider.servers) == 1
        assert provider.deleted == ["sbx-0"]


class TestRlExternalTrainingMintAndRollout:
    """End-to-end contract for minting an rl_trainer key via generate_secret_key,
    reading /simulate/api/rl-access/<id>/, and executing the documented Open Reward
    Standard flow on the train split while refusing the held-out test split."""

    def test_owner_mints_rl_trainer_key_and_runs_documented_open_reward_flow(
        self, auth_client, lock, provider
    ):
        env_id = str(lock.environment_id)

        # 1. Owner inspects RL access metadata for the locked environment.
        access_resp = auth_client.get(f"/simulate/api/rl-access/{env_id}/")
        assert access_resp.status_code == 200, access_resp.content
        access = access_resp.json()
        assert access["locked"] is True
        assert access["lock"]["served_to_trainers"] is True
        assert access["lock"]["env_name"] == ENV
        assert access["lock"]["train_tasks"] > 0
        assert access["lock"]["test_tasks"] > 0
        assert access["lock"]["base_url"].endswith("/simulate/api/rl/v1")

        # 2. The legacy wrong field name (`environment_id`) is rejected by strict validation.
        bad_mint = auth_client.post(
            "/accounts/key/generate_secret_key/",
            {
                "key_name": "bad-rl-trainer",
                "type": "rl_trainer",
                "environment_id": env_id,
            },
            format="json",
        )
        assert bad_mint.status_code == 400

        # 3. Minting with `simulation_environment_id` succeeds and returns api_key + secret_key.
        mint_resp = auth_client.post(
            "/accounts/key/generate_secret_key/",
            {
                "key_name": "external-rl-trainer",
                "type": "rl_trainer",
                "simulation_environment_id": env_id,
            },
            format="json",
        )
        assert mint_resp.status_code == 200, mint_resp.content
        mint_body = mint_resp.json()
        key_payload = mint_body.get("result", mint_body)
        api_key = key_payload["api_key"]
        secret_key = key_payload["secret_key"]
        assert api_key and secret_key

        # 4. Authenticate with X-Api-Key + X-Secret-Key (the documented headers) and run the flow.
        minted_client = _Client()
        minted_client.credentials(
            HTTP_X_API_KEY=api_key,
            HTTP_X_SECRET_KEY=secret_key,
        )
        env_name = access["lock"]["env_name"]

        # Open session via SSE create_session.
        sid = _open(minted_client, env=env_name)
        assert sid

        # List train-split tasks via POST /tasks; test split must be refused.
        train_resp = _call(
            minted_client, "post", "/tasks", sid, {"split": "train"}, env=env_name
        )
        assert train_resp.status_code == 200, train_resp.content
        assert len(train_resp.json()["tasks"]) == access["lock"]["train_tasks"]

        test_refused = _call(
            minted_client, "post", "/tasks", sid, {"split": "test"}, env=env_name
        )
        assert test_refused.status_code in (400, 403)

        # Create episode on train task 0, inspect tools, execute tool + terminal tool, read SSE reward.
        created = _create(
            minted_client, sid, {"split": "train", "index": 0}, env=env_name
        )
        assert created.status_code == 200, created.content

        tools = json.loads(
            _content(_call(minted_client, "get", "/task_tools", sid, env=env_name))
        )
        terminal_name = tools["terminal_tool"]["name"]
        step = _call(
            minted_client,
            "post",
            "/call",
            sid,
            {"name": "lookup_order", "input": {}},
            env=env_name,
        )
        assert step.status_code == 200
        end = _call(
            minted_client,
            "post",
            "/call",
            sid,
            {"name": terminal_name, "input": {}},
            env=env_name,
        )
        assert end.status_code == 200
        end_payload = json.loads(dict(_events(_content(end)))["end"])
        assert end_payload["output"]["finished"] is True
        assert end_payload["output"]["reward"] == 1.0

        # Clean up episode and session.
        assert (
            _call(minted_client, "post", "/delete", sid, env=env_name).status_code
            == 200
        )
        assert (
            _call(
                minted_client, "post", "/delete_session", sid, env=env_name
            ).status_code
            == 200
        )

    def test_second_mint_for_the_same_environment_needs_its_own_key_name(
        self, auth_client, lock
    ):
        env_id = str(lock.environment_id)

        def mint(name):
            return auth_client.post(
                "/accounts/key/generate_secret_key/",
                {
                    "key_name": name,
                    "type": "rl_trainer",
                    "simulation_environment_id": env_id,
                },
                format="json",
            )

        first = mint(f"rl-trainer-{env_id[:8]}-a1")
        assert first.status_code == 200, first.content
        # Key names are unique per organization: reusing one is refused, which is why
        # the Train externally tab gives every mint its own suffix.
        assert mint(f"rl-trainer-{env_id[:8]}-a1").status_code == 400
        second = mint(f"rl-trainer-{env_id[:8]}-b2")
        assert second.status_code == 200, second.content


class TestRlAccessContract:
    def test_train_my_model_row_has_no_session_id_and_fits_the_contract(self):
        from simulate.serializers.rl_access import RlAccessResponseSerializer

        body = {
            "environment_id": "6f1c2a90-0000-4000-8000-000000000000",
            "locked": True,
            "lock": None,
            "sessions": [
                {
                    "kind": "train_my_model",
                    "session_id": None,
                    "run_id": "run-1",
                    "episode_id": "ep-1",
                    "task": "t1",
                    "split": "train",
                    "release": {"lock": "v1", "reward_version": "r1"},
                    "reward_version": "r1",
                    "status": "complete",
                    "ended": None,
                    "reward": 1.0,
                    "scored": True,
                    "grading": None,
                    "cancel_reason": None,
                    "opened_at": None,
                    "finished_at": None,
                    "ended_at": None,
                }
            ],
        }
        serializer = RlAccessResponseSerializer(data=body)
        assert serializer.is_valid(), serializer.errors

    def test_whole_agent_row_and_lock_weighted_rewards_fit_contract(self):
        from simulate.serializers.rl_access import RlAccessResponseSerializer

        body = {
            "environment_id": "6f1c2a90-0000-4000-8000-000000000000",
            "locked": True,
            "lock": {
                "label": "v1",
                "train_tasks": 5,
                "test_tasks": 2,
                "servable_train_tasks": 5,
                "unserved_count": 0,
                "served_to_trainers": True,
                "env_name": "retail",
                "model_env_name": "retail",
                "base_url": "http://localhost:8000/simulate/api/rl/v1",
                "reward_version": "futureagi.reward.v2",
                "weighted_rewards": ["futureagi.reward.weighted_subgoals.v1"],
            },
            "sessions": [
                {
                    "kind": "whole_agent",
                    "session_id": "6f1c2a90-0000-4000-8000-000000000001",
                    "run_id": None,
                    "episode_id": None,
                    "task": "t1",
                    "split": "train",
                    "release": {"lock": "v1", "reward_version": "futureagi.reward.v2"},
                    "reward_version": "futureagi.reward.v2",
                    "weighted_reward_definition": "futureagi.reward.weighted_subgoals.v1",
                    "training_run": "run-1",
                    "round": 1,
                    "checkpoint": "ckpt-1",
                    "status": "complete",
                    "ended": "end_conversation",
                    "reward": 0.0,
                    "scored": True,
                    "grading": {"graded": True, "weighted_reward": {"value": 0.4}},
                    "cancel_reason": None,
                    "opened_at": None,
                    "finished_at": None,
                    "ended_at": None,
                }
            ],
        }
        serializer = RlAccessResponseSerializer(data=body)
        assert serializer.is_valid(), serializer.errors

    def test_ready_rl_access_view_keeps_its_docstring(self):
        from simulate.views.rl_front_door import ReadyRlAccessView

        assert ReadyRlAccessView.__doc__
        assert ReadyRlAccessView.swagger_schema is None


class TestWeightedRewardOptIn:
    """U64-U68, U73: weighted reward session opt-in, validation, and /create relay."""

    def test_rlsession_weighted_reward_default_is_empty(self, lock):
        session = RlSession.no_workspace_objects.create(
            organization=lock.environment.organization,
            locked_version=lock,
            sandbox_token="t-default",
            last_seen_at=timezone.now(),
            expires_at=timezone.now(),
        )
        assert session.weighted_reward == ""

    def test_create_session_with_known_weighted_reward_stores_it(
        self, trainer, lock, provider
    ):
        resp = trainer.post(
            f"{BASE}/create_session",
            HTTP_X_DEPLOYMENT=ENV,
            HTTP_X_FI_WEIGHTED_REWARD=rl_sessions.WEIGHTED_REWARD_V1,
            **STREAM,
        )
        assert resp.status_code == 200, _content(resp)
        sid = dict(_events(_content(resp)))["task_id"]
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.weighted_reward == rl_sessions.WEIGHTED_REWARD_V1

    def test_create_session_with_unknown_weighted_reward_is_400_and_creates_no_row(
        self, trainer, lock, provider
    ):
        before = RlSession.no_workspace_objects.count()
        resp = trainer.post(
            f"{BASE}/create_session",
            HTTP_X_DEPLOYMENT=ENV,
            HTTP_X_FI_WEIGHTED_REWARD="futureagi.reward.weighted_subgoals.v9",
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "weighted_reward_invalid"
        assert RlSession.no_workspace_objects.count() == before

    @pytest.mark.parametrize("header_value", [None, "", "   "])
    def test_create_session_without_or_blank_weighted_reward_defaults_empty(
        self, trainer, lock, provider, header_value
    ):
        kwargs = {"HTTP_X_DEPLOYMENT": ENV, **STREAM}
        if header_value is not None:
            kwargs["HTTP_X_FI_WEIGHTED_REWARD"] = header_value
        resp = trainer.post(f"{BASE}/create_session", **kwargs)
        assert resp.status_code == 200, _content(resp)
        sid = dict(_events(_content(resp)))["task_id"]
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.weighted_reward == ""

    def test_create_relays_session_weighted_reward_and_record_start_does_not_receive_it(
        self, trainer, lock, provider, monkeypatch
    ):
        resp = trainer.post(
            f"{BASE}/create_session",
            HTTP_X_DEPLOYMENT=ENV,
            HTTP_X_FI_WEIGHTED_REWARD=rl_sessions.WEIGHTED_REWARD_V1,
            **STREAM,
        )
        assert resp.status_code == 200, _content(resp)
        sid = dict(_events(_content(resp)))["task_id"]

        seen_vetted = []
        orig_record_start = rl_sessions.record_start

        def spy_record_start(session, vetted, playable):
            seen_vetted.append(dict(vetted))
            return orig_record_start(session, vetted, playable)

        monkeypatch.setattr(rl_sessions, "record_start", spy_record_start)

        created = _create(trainer, sid, {"split": "train", "index": 0})
        assert created.status_code == 200, created.content
        assert (
            provider.server.created["weighted_reward"] == rl_sessions.WEIGHTED_REWARD_V1
        )
        assert seen_vetted and "weighted_reward" not in seen_vetted[0]

    def test_create_refuses_client_weighted_reward_when_session_did_not_ask(
        self, trainer, lock, provider
    ):
        sid = _open(trainer)
        created = _create(
            trainer,
            sid,
            {
                "split": "train",
                "index": 0,
                "weighted_reward": rl_sessions.WEIGHTED_REWARD_V1,
            },
        )
        assert created.status_code == 400
        assert created.json()["error"] == "weighted_reward_header_required"
        assert provider.server is None

    def test_create_session_refuses_weighted_reward_on_cua_surface_and_advertises_empty(
        self, trainer, lock, provider, monkeypatch
    ):
        before = RlSession.no_workspace_objects.count()
        monkeypatch.setattr(
            "simulate.services.rl_built.cua_rl_refusal",
            lambda *a, **k: None,
        )
        monkeypatch.setattr(
            "simulate.services.browser_surface.detect_surface_kind",
            lambda *a, **k: "browser",
        )
        resp = trainer.post(
            f"{BASE}/create_session",
            HTTP_X_DEPLOYMENT=ENV,
            HTTP_X_FI_WEIGHTED_REWARD=rl_sessions.WEIGHTED_REWARD_V1,
            **STREAM,
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "weighted_reward_invalid"
        assert RlSession.no_workspace_objects.count() == before

        key_resp = trainer.get(f"{BASE}/check_key", {"env_name": ENV})
        assert key_resp.status_code == 200
        assert key_resp.json()["environment"]["weighted_rewards"] == []

    def test_check_key_advertises_weighted_rewards_for_chat_environment(
        self, trainer, lock, provider
    ):
        key_resp = trainer.get(f"{BASE}/check_key", {"env_name": ENV})
        assert key_resp.status_code == 200
        assert key_resp.json()["environment"]["weighted_rewards"] == [
            rl_sessions.WEIGHTED_REWARD_V1
        ]

    def test_create_maps_sandbox_unknown_weighted_reward_without_leaking(
        self, trainer, lock, provider, monkeypatch
    ):
        sid = _open(trainer)
        orig_relay = rl_sessions.relay_buffered

        def sandbox_400(session, method, path, body=b"", **kwargs):
            if path == "create":
                return (
                    400,
                    b'{"detail": "unknown_weighted_reward: supported: futureagi.reward.weighted_subgoals.v1"}',
                    "application/json",
                )
            return orig_relay(session, method, path, body, **kwargs)

        monkeypatch.setattr(rl_sessions, "relay_buffered", sandbox_400)
        resp = _create(trainer, sid, {"split": "train", "index": 0})
        assert resp.status_code == 400
        assert resp.json()["error"] == "weighted_reward_invalid"
        assert "unknown_weighted_reward" not in resp.content.decode("utf-8")
