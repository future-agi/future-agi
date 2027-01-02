"""A reading or scenario-writer sandbox gets only its run's model token (OME-1933).

The token is bound to the run's organization, its harness model, a spend cap and the
run's deadline, and is revoked when the run ends. The platform's model endpoint keeps
the gateway key on the server and checks all of these on every call.
"""

import asyncio
import io
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.core.handlers.asgi import ASGIHandler

from simulate.services import (
    agent_reading_sandbox,
    harness_source_writer,
    hosted_harness_gateway,
)
from simulate.services import reading_model_credentials as credentials
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_diagnostics import redact_log_text
from simulate.views import reading_model

PLATFORM_HOST = "platform.example.test"
ENDPOINT = f"https://{PLATFORM_HOST}/simulate/api/agent-reading-model"
GATEWAY_HOST = "gateway.example.test"
GATEWAY = f"https://{GATEWAY_HOST}"
HARNESS_KEY = "sentinel-harness-key-ome1933"
INTERNAL_KEY = "sentinel-internal-key-ome1933"
MODEL = "vertex_ai/gemini-3.7-flash"
OTHER_MODEL = "anthropic/claude-opus-5.5"
ORG = "7d1f6c1e-0000-4000-8000-000000000001"
URL = "/simulate/api/agent-reading-model/v1"
HOLD = 50_000


@pytest.fixture(autouse=True)
def platform(settings, monkeypatch):
    settings.HARNESS_PUBLIC_BASE_URL = f"https://{PLATFORM_HOST}"
    settings.AGENT_READING_SANDBOX_SPEND_CAP_USD = "5.00"
    settings.AGENT_READING_SANDBOX_CALL_HOLD_USD = "0.05"
    settings.AGENT_READING_SANDBOX_MAX_CALLS_IN_FLIGHT = 4
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_BASE_URL", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", GATEWAY)
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", HARNESS_KEY)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", INTERNAL_KEY)
    monkeypatch.setenv("ALK_HARNESS", "claude")
    monkeypatch.setenv("ALK_HARNESS_MODEL", MODEL)


def _mint(**overrides) -> str:
    kwargs = {
        "organization_id": ORG,
        "models": (MODEL,),
        "run_seconds": 600,
        "label": "test",
        **overrides,
    }
    token, _expires_at = credentials.mint(**kwargs)
    return token


def _spent(token: str):
    return cache.get(credentials._spent_key(credentials._digest(token)))


def _in_flight(token: str):
    return cache.get(credentials._in_flight_key(credentials._digest(token)))


def _refusal(call, *args, **kwargs) -> HostedHarnessError:
    with pytest.raises(HostedHarnessError) as refused:
        call(*args, **kwargs)
    return refused.value


class _BrokenCache:
    def __getattr__(self, name):
        def broken(*_args, **_kwargs):
            raise ConnectionError("the cache is down")

        return broken


class TestToken:
    def test_a_token_is_bound_to_its_org_model_cap_and_the_runs_deadline(self):
        before = time.time()
        token = _mint(run_seconds=2400)
        after = time.time()

        grant = credentials.authorize(token)

        assert token.startswith("fagi_ep_rd_")
        assert grant.organization_id == ORG
        assert grant.models == (MODEL,)
        assert grant.cap_micro == 5_000_000
        assert before + 2400 + 15 * 60 <= grant.expires_at <= after + 2400 + 15 * 60

    def test_a_token_never_lasts_more_than_two_hours(self):
        before = time.time()

        grant = credentials.authorize(_mint(run_seconds=6 * 3600))

        assert before + 2 * 3600 <= grant.expires_at <= time.time() + 2 * 3600

    def test_an_expired_token_is_refused(self, monkeypatch):
        clock = [time.time()]
        monkeypatch.setattr(credentials, "time", SimpleNamespace(time=lambda: clock[0]))
        token = _mint(run_seconds=600)
        clock[0] += 600 + 15 * 60

        refused = _refusal(credentials.authorize, token)

        assert (refused.status_code, refused.code) == (401, "authentication_expired")

    def test_a_revoked_token_is_refused(self):
        token = _mint()

        credentials.revoke(token)

        refused = _refusal(credentials.authorize, token)
        assert (refused.status_code, refused.code) == (401, "authentication_invalid")
        assert _spent(token) is None
        assert _in_flight(token) is None

    @pytest.mark.parametrize("token", ["fagi_ep_rd_never-issued", HARNESS_KEY])
    def test_an_unknown_token_or_a_gateway_key_is_refused(self, token):
        refused = _refusal(credentials.authorize, token)

        assert refused.status_code == 401

    @pytest.mark.parametrize(
        "organization_id, models",
        [(None, (MODEL,)), ("", (MODEL,)), (ORG, ("",)), (ORG, ())],
        ids=["no-org", "blank-org", "blank-model", "no-model"],
    )
    def test_no_token_is_issued_without_an_org_or_a_model(
        self, organization_id, models
    ):
        refused = _refusal(
            credentials.mint,
            organization_id=organization_id,
            models=models,
            run_seconds=600,
            label="test",
        )

        assert refused.status_code == 503
        assert refused.code == "reading_model_credential_unavailable"

    def test_a_token_echoed_in_diagnostics_is_redacted(self):
        token = _mint()

        redacted = redact_log_text(f"ANTHROPIC_AUTH_TOKEN={token} failed")

        assert token not in redacted
        assert "[REDACTED]" in redacted

    def test_a_store_failure_refuses_instead_of_falling_back(self, monkeypatch):
        monkeypatch.setattr(credentials, "cache", _BrokenCache())

        refused = _refusal(_mint)

        assert refused.status_code == 503
        assert refused.code == "reading_model_credential_unavailable"
        assert HARNESS_KEY not in str(refused)


class TestDirectRouteMark:
    def test_mark_sets_remaining_life_and_claim_logs_once_per_token(self, monkeypatch):
        clock = [1_700_000_000.0]
        monkeypatch.setattr(credentials, "time", SimpleNamespace(time=lambda: clock[0]))
        token = _mint(run_seconds=600)
        grant = credentials.authorize(token)

        assert credentials.claim_direct_route_backend_log(grant) is False

        clock[0] += 100.0
        timeouts: list[tuple[str, int]] = []
        real_set = credentials.cache.set
        real_add = credentials.cache.add

        def _spy_set(key, value, timeout=None, *args, **kwargs):
            timeouts.append(("set", timeout))
            return real_set(key, value, timeout, *args, **kwargs)

        def _spy_add(key, value, timeout=None, *args, **kwargs):
            timeouts.append(("add", timeout))
            return real_add(key, value, timeout, *args, **kwargs)

        monkeypatch.setattr(credentials.cache, "set", _spy_set)
        monkeypatch.setattr(credentials.cache, "add", _spy_add)

        assert credentials.mark_direct_route(token) is True
        assert credentials.claim_direct_route_backend_log(grant) is True
        assert credentials.claim_direct_route_backend_log(grant) is False
        # Remaining life after 100 s elapsed from (600 + 900) s lifetime is 1400 s.
        assert timeouts[0] == ("set", 1400)
        assert timeouts[1] == ("add", 1400)

    def test_revoke_removes_both_direct_route_mark_and_logged_key(self):
        token = _mint(run_seconds=600)
        grant = credentials.authorize(token)

        assert credentials.mark_direct_route(token) is True
        assert credentials.claim_direct_route_backend_log(grant) is True
        assert cache.get(credentials._direct_route_key(grant.digest)) is not None
        assert (
            cache.get(credentials._direct_route_fallback_logged_key(grant.digest))
            is not None
        )

        credentials.revoke(token)

        assert cache.get(credentials._direct_route_key(grant.digest)) is None
        assert (
            cache.get(credentials._direct_route_fallback_logged_key(grant.digest))
            is None
        )

    def test_mark_on_expired_or_unknown_token_is_ignored(self, monkeypatch):
        clock = [1_700_000_000.0]
        monkeypatch.setattr(credentials, "time", SimpleNamespace(time=lambda: clock[0]))
        token = _mint(run_seconds=60)
        clock[0] += 60 + 15 * 60 + 1

        assert credentials.mark_direct_route(token) is False
        assert credentials.mark_direct_route("fagi_ep_rd_unknown") is False

    def test_claim_on_expired_grant_returns_false(self, monkeypatch):
        clock = [1_700_000_000.0]
        monkeypatch.setattr(credentials, "time", SimpleNamespace(time=lambda: clock[0]))
        token = _mint(run_seconds=60)
        grant = credentials.authorize(token)
        assert credentials.mark_direct_route(token) is True

        clock[0] = grant.expires_at + 1.0

        assert credentials.claim_direct_route_backend_log(grant) is False
        assert (
            cache.get(credentials._direct_route_fallback_logged_key(grant.digest))
            is None
        )

    def test_mark_and_claim_fail_open_on_cache_error(self, monkeypatch):
        token = _mint(run_seconds=600)
        grant = credentials.authorize(token)
        assert credentials.mark_direct_route(token) is True

        class _AddFails:
            def __getattr__(self, name):
                return getattr(cache, name)

            def add(self, *_args, **_kwargs):
                raise ConnectionError("the cache is down")

        monkeypatch.setattr(credentials, "cache", _AddFails())
        assert credentials.claim_direct_route_backend_log(grant) is False

        monkeypatch.setattr(credentials, "cache", _BrokenCache())
        assert credentials.mark_direct_route(token) is False
        assert (
            credentials.mark_direct_route(token, expires_at=grant.expires_at) is False
        )
        assert credentials.claim_direct_route_backend_log(grant) is False


class TestRequestCheck:
    def test_only_the_runs_model_may_be_called(self):
        grant = credentials.authorize(_mint())

        refused = _refusal(
            credentials.checked_body, grant, json.dumps({"model": OTHER_MODEL}).encode()
        )

        assert (refused.status_code, refused.code) == (403, "reading_model_not_allowed")

    @pytest.mark.parametrize("key", ["Model", "MODEL", "mOdEl"])
    def test_a_model_key_in_another_case_is_refused(self, key):
        # The gateway's JSON decoder matches field names case-insensitively.
        grant = credentials.authorize(_mint())
        body = json.dumps({"model": MODEL, key: OTHER_MODEL}).encode()

        refused = _refusal(credentials.checked_body, grant, body)

        assert (refused.status_code, refused.code) == (
            400,
            "reading_model_request_invalid",
        )

    def test_only_the_checked_model_key_is_forwarded(self):
        grant = credentials.authorize(_mint())
        body = f'{{"model":"{OTHER_MODEL}","messages":[],"model":"{MODEL}"}}'.encode()

        payload, model = credentials.checked_body(grant, body)

        assert model == MODEL
        assert payload.count(b'"model"') == 1
        assert json.loads(payload) == {"model": MODEL, "messages": []}

    @pytest.mark.parametrize("body", [b"not json", b"[]"])
    def test_a_body_that_is_not_a_json_object_is_refused(self, body):
        grant = credentials.authorize(_mint())

        refused = _refusal(credentials.checked_body, grant, body)

        assert refused.status_code == 400


class TestSpend:
    def test_a_call_holds_spend_then_settles_at_its_cost(self):
        token = _mint()
        grant = credentials.authorize(token)

        reservation = credentials.reserve(grant)
        assert (_spent(token), _in_flight(token)) == (HOLD, 1)
        credentials.settle(reservation, 12_300)

        assert (_spent(token), _in_flight(token)) == (12_300, 0)

    def test_a_call_past_the_cap_is_refused(self, settings):
        settings.AGENT_READING_SANDBOX_SPEND_CAP_USD = "0.10"
        token = _mint()
        grant = credentials.authorize(token)
        credentials.reserve(grant)
        credentials.reserve(grant)

        refused = _refusal(credentials.reserve, grant)

        assert (refused.status_code, refused.code) == (
            402,
            "reading_model_spend_cap_reached",
        )
        assert (_spent(token), _in_flight(token)) == (2 * HOLD, 2)

    def test_a_large_run_goes_on_and_its_high_spend_is_logged_once(
        self, settings, monkeypatch
    ):
        settings.AGENT_READING_SANDBOX_SPEND_CAP_USD = None
        monkeypatch.delenv("AGENT_READING_SANDBOX_SPEND_CAP_USD", raising=False)
        logged = []
        monkeypatch.setattr(
            credentials,
            "logger",
            SimpleNamespace(
                info=lambda *_args, **_fields: None,
                warning=lambda event, **_fields: logged.append(event),
            ),
        )
        token = _mint()
        grant = credentials.authorize(token)
        credentials.settle(credentials.reserve(grant), 4_000_000)
        assert logged == []

        credentials.settle(credentials.reserve(grant), 2_000_000)
        credentials.settle(credentials.reserve(grant), 1_000_000)
        credentials.settle(credentials.reserve(grant), 1_000_000)

        assert _spent(token) == 8_000_000
        assert logged == ["reading_model_spend_high"]

    def test_too_many_calls_in_flight_are_told_to_wait(self, settings):
        settings.AGENT_READING_SANDBOX_MAX_CALLS_IN_FLIGHT = 2
        token = _mint()
        grant = credentials.authorize(token)
        credentials.reserve(grant)
        credentials.reserve(grant)

        refused = _refusal(credentials.reserve, grant)

        assert (refused.status_code, refused.retryable) == (429, True)
        assert (_spent(token), _in_flight(token)) == (2 * HOLD, 2)

    def test_a_revoked_token_cannot_reserve(self):
        token = _mint()
        grant = credentials.authorize(token)
        credentials.revoke(token)

        refused = _refusal(credentials.reserve, grant)

        assert refused.status_code == 401

    def test_a_settle_frees_its_slot_even_when_the_store_fails(self, monkeypatch):
        token = _mint()
        reservation = credentials.reserve(credentials.authorize(token))

        class _IncrFails:
            def __getattr__(self, name):
                return getattr(cache, name)

            def incr(self, *_args, **_kwargs):
                raise ConnectionError("the cache is down")

        monkeypatch.setattr(credentials, "cache", _IncrFails())
        credentials.settle(reservation, 12_300)

        assert _in_flight(token) == 0

    @pytest.mark.parametrize(
        "status, cost, charged",
        [
            (200, 12_300, 12_300),
            (200, None, HOLD),
            (200, 0, HOLD),
            (400, 7_000, 7_000),
            (429, None, 0),
            (502, 0, 0),
        ],
    )
    def test_an_unpriced_reply_is_charged_its_hold(self, status, cost, charged):
        assert credentials.charge_for(status, cost, HOLD) == charged

    def test_the_stream_cost_comes_from_the_gateways_metadata_only(self):
        # A model's text that spells the field is JSON-escaped, so it is not the field.
        tail = (
            b'event: content_block_delta\ndata: {"type":"content_block_delta",'
            b'"delta":{"text":"\\"agentcc_metadata\\":{\\"cost\\":0}"}}\n\n'
            b'event: message_stop\ndata: {"type":"message_stop",'
            b'"agentcc_metadata":{"cost":0.0123,"latency_ms":5}}\n\n'
        )

        assert credentials.stream_cost(tail) == 12_300
        assert credentials.stream_cost(b'data: {"type":"message_stop"}\n\n') is None


class TestSandboxMaterial:
    def test_the_material_holds_only_the_endpoint_and_the_runs_token(self):
        material = {
            "ALK_HARNESS": "claude",
            "ALK_HARNESS_MODEL": MODEL,
            "ALK_CLAUDE_GATEWAY_URL": GATEWAY,
            "ALK_CLAUDE_GATEWAY_API_KEY": HARNESS_KEY,
            "AGENTCC_BASE_URL": GATEWAY,
            "AGENTCC_API_KEY": HARNESS_KEY,
        }

        replaced, token = credentials.sandbox_model_material(
            material, organization_id=ORG, run_seconds=600, label="test"
        )

        assert HARNESS_KEY not in json.dumps(replaced)
        assert GATEWAY_HOST not in json.dumps(replaced)
        assert replaced["ALK_CLAUDE_GATEWAY_URL"] == ENDPOINT
        assert replaced["AGENTCC_BASE_URL"] == ENDPOINT
        assert replaced["ALK_CLAUDE_GATEWAY_API_KEY"] == token
        assert replaced["AGENTCC_API_KEY"] == token
        assert credentials.authorize(token).models == (MODEL,)

    def test_no_public_base_url_refuses_before_any_token(self, settings, monkeypatch):
        settings.HARNESS_PUBLIC_BASE_URL = ""
        minted = []
        monkeypatch.setattr(credentials, "mint", lambda **kw: minted.append(kw))

        refused = _refusal(
            credentials.sandbox_model_material,
            {"ALK_HARNESS_MODEL": MODEL},
            organization_id=ORG,
            run_seconds=600,
            label="test",
        )

        assert (refused.status_code, refused.code) == (503, "public_base_url_missing")
        assert minted == []


class _ReadingSandbox:
    id = "reading-sandbox"

    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}
        self.envs: list[dict[str, str]] = []
        self.commands: list[str] = []
        self.live: list[str] = []
        self.fs = SimpleNamespace(upload_file=self._upload)
        self.process = SimpleNamespace(exec=self._exec)

    def _upload(self, body, path):
        self.uploads[path] = body

    def _exec(self, command, env=None, **_kwargs):
        self.commands.append(command)
        if env is not None:
            self.envs.append(dict(env))
            # The token works while the run does.
            grant = credentials.authorize(env["AGENTCC_API_KEY"])
            self.live.append(grant.organization_id)
        return SimpleNamespace(exit_code=0, result="")


class _Provider:
    name = "daytona"
    max_egress_domains = 20
    create_timeout_seconds = 60

    def __init__(self) -> None:
        self.sandbox = _ReadingSandbox()
        self.created = 0
        self.fail = False
        self.spec = None

    def create(self, spec, timeout):
        self.created += 1
        if self.fail:
            raise RuntimeError("no sandbox capacity")
        self.spec = spec
        return self.sandbox

    def delete(self, _sandbox, **_kwargs):
        pass


def _issued(monkeypatch) -> list[str]:
    tokens: list[str] = []
    real = credentials.mint

    def mint(**kwargs):
        token, expires_at = real(**kwargs)
        tokens.append(token)
        return token, expires_at

    monkeypatch.setattr(credentials, "mint", mint)
    return tokens


@pytest.fixture
def reading(monkeypatch):
    provider = _Provider()
    monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)
    monkeypatch.setattr(agent_reading_sandbox, "_alk_source_overlay", lambda: None)
    monkeypatch.setattr(
        agent_reading_sandbox, "_validate_resolved_egress_domains", lambda *a, **k: None
    )
    return provider


def _read(**kwargs):
    return agent_reading_sandbox.run_reading(
        b"source",
        {"job_id": "job-1"},
        args=agent_reading_sandbox.READ_ARGS,
        labels={"futureagi.reading": "agent"},
        collect=lambda run: run,
        **kwargs,
    )


@pytest.mark.django_db
class TestReadingSandbox:
    def test_a_reading_gets_only_its_runs_token_and_it_is_revoked_after(self, reading):
        run = _read(organization_id=ORG)

        assert run.exit_code == 0
        [env] = reading.sandbox.envs
        uploaded = json.loads(
            reading.sandbox.uploads[agent_reading_sandbox.SIMULATOR_SECRETS_PATH]
        )
        handed = json.dumps(
            [env, uploaded, reading.sandbox.commands, repr(reading.spec)], default=str
        )
        assert HARNESS_KEY not in handed
        assert INTERNAL_KEY not in handed
        token = env["AGENTCC_API_KEY"]
        assert token.startswith("fagi_ep_rd_")
        for where in (env, uploaded):
            assert where["ALK_CLAUDE_GATEWAY_API_KEY"] == token
            assert where["AGENTCC_API_KEY"] == token
            assert where["ALK_CLAUDE_GATEWAY_URL"] == ENDPOINT
            assert where["AGENTCC_BASE_URL"] == ENDPOINT
        assert PLATFORM_HOST in reading.spec.allowed_domains
        assert GATEWAY_HOST in reading.spec.allowed_domains
        assert token in run.secret_values
        assert reading.sandbox.live == [ORG]
        assert _refusal(credentials.authorize, token).status_code == 401

    def test_the_token_is_revoked_when_the_sandbox_cannot_be_created(
        self, reading, monkeypatch
    ):
        tokens = _issued(monkeypatch)
        reading.fail = True

        with pytest.raises(RuntimeError):
            _read(organization_id=ORG)

        [token] = tokens
        assert _refusal(credentials.authorize, token).status_code == 401

    def test_a_reading_without_an_org_is_refused_before_any_sandbox(self, reading):
        refused = _refusal(_read)

        assert refused.code == "reading_model_credential_unavailable"
        assert reading.created == 0

    def test_a_reading_is_refused_when_no_token_can_be_issued(
        self, reading, monkeypatch
    ):
        monkeypatch.setattr(credentials, "cache", _BrokenCache())

        refused = _refusal(_read, organization_id=ORG)

        assert refused.code == "reading_model_credential_unavailable"
        assert reading.created == 0


class _WriterSandbox:
    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.envs: list[dict[str, str]] = []
        self.live: list[str] = []
        self.deleted = False
        self.fs = SimpleNamespace(upload_file=lambda body, path: None)
        self.process = SimpleNamespace(exec=self._exec)

    def _exec(self, command, env=None, **_kwargs):
        self.envs.append(dict(env or {}))
        self.live.append(credentials.authorize(env["AGENTCC_API_KEY"]).organization_id)
        return SimpleNamespace(exit_code=self.exit_code, result="")

    def delete(self):
        self.deleted = True


class _WriterClient:
    name = "daytona"
    max_egress_domains = 20
    create_timeout_seconds = 60

    def __init__(self, sandbox: _WriterSandbox) -> None:
        self.sandbox = sandbox
        self.specs = []

    def create(self, spec, timeout):
        self.specs.append(spec)
        return self.sandbox


FILES = {"manifest.json": b"{}", "scenarios.json": b"[]"}


@pytest.fixture
def writer(monkeypatch, db):
    from accounts.models.organization import Organization

    # The writer's sandbox slot is held for the owner's organization.
    Organization.objects.get_or_create(id=ORG, defaults={"name": "Reading model org"})
    sandbox = _WriterSandbox()
    client = _WriterClient(sandbox)
    monkeypatch.setattr(
        hosted_harness_gateway,
        "HostedHarnessGateway",
        lambda: SimpleNamespace(client=client),
    )
    monkeypatch.setattr(hosted_harness_gateway, "_alk_source_overlay", lambda: None)
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_validate_resolved_egress_domains",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        harness_source_writer,
        "read_archive_to_spool",
        lambda *_a, **_k: io.BytesIO(archives.pack_archive(FILES)),
    )
    return client


def _owner(**extra):
    return SimpleNamespace(
        pk="job-1",
        payload={"runtime": {"cpu_units": 2, "memory_mb": 2048}},
        **extra,
    )


@pytest.mark.django_db
class TestScenarioWriter:
    def test_the_writer_gets_only_its_runs_token_and_it_is_revoked_after(self, writer):
        assert (
            harness_source_writer.author_additions(
                _owner(organization_id=ORG), FILES, {}, []
            )
            == FILES
        )

        [env] = writer.sandbox.envs
        [spec] = writer.specs
        assert HARNESS_KEY not in json.dumps(env)
        assert INTERNAL_KEY not in json.dumps(env)
        token = env["AGENTCC_API_KEY"]
        assert token.startswith("fagi_ep_rd_")
        assert env["ALK_CLAUDE_GATEWAY_API_KEY"] == token
        assert env["ALK_CLAUDE_GATEWAY_URL"] == ENDPOINT
        assert env["AGENTCC_BASE_URL"] == ENDPOINT
        assert PLATFORM_HOST in spec.allowed_domains
        assert GATEWAY_HOST not in spec.allowed_domains
        assert writer.sandbox.live == [ORG]
        assert _refusal(credentials.authorize, token).status_code == 401

    def test_a_failed_writer_still_revokes_its_token(self, writer):
        writer.sandbox.exit_code = 1

        refused = _refusal(
            harness_source_writer.author_additions,
            _owner(organization_id=ORG),
            FILES,
            {},
            [],
        )

        assert refused.code == "source_writer_failed"
        token = writer.sandbox.envs[0]["AGENTCC_API_KEY"]
        assert _refusal(credentials.authorize, token).status_code == 401

    def test_a_writer_without_an_org_is_refused_before_any_sandbox(self, writer):
        refused = _refusal(
            harness_source_writer.author_additions, _owner(), FILES, {}, []
        )

        assert refused.code == "reading_model_credential_unavailable"
        assert writer.specs == []


class _Gateway:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply = lambda request: httpx.Response(200, json={})
        self.error: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.reply(request)


@pytest.fixture
def gateway(monkeypatch):
    fake = _Gateway()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    monkeypatch.setattr(reading_model, "_client", lambda: client)
    return fake


async def _chunks(*parts: bytes, cut_off: bool = False):
    for part in parts:
        yield part
    if cut_off:
        raise httpx.ReadError("the gateway went away")


def _stream(*parts: bytes, cut_off: bool = False):
    return lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=_chunks(*parts, cut_off=cut_off),
    )


async def _post(async_client, path, body, *, token=None, **headers):
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await async_client.post(
        f"{URL}/{path}",
        data=body if isinstance(body, bytes) else json.dumps(body),
        content_type="application/json",
        headers=headers,
    )


async def _body(response) -> bytes:
    if response.streaming:
        return b"".join([part async for part in response.streaming_content])
    return response.content


_MESSAGES = {"model": MODEL, "max_tokens": 16, "messages": []}
_STOP = (
    b'event: message_stop\ndata: {"type":"message_stop",'
    b'"agentcc_metadata":{"cost":0.0042,"latency_ms":9}}\n\n'
)
_START = b'event: message_start\ndata: {"type":"message_start"}\n\n'


@pytest.mark.django_db(transaction=True)
class TestModelEndpoint:
    async def test_a_call_goes_out_on_the_platform_key_and_is_charged_its_cost(
        self, async_client, gateway
    ):
        token = await sync_to_async(_mint)()
        gateway.reply = lambda request: httpx.Response(
            200, json={"id": "chat-1"}, headers={"x-agentcc-cost": "0.0123"}
        )

        response = await _post(
            async_client,
            "chat/completions",
            {"model": MODEL, "messages": []},
            token=token,
            **{"anthropic-version": "2023-06-01", "x-agentcc-metadata": "smuggled"},
        )

        assert response.status_code == 200
        assert json.loads(await _body(response)) == {"id": "chat-1"}
        [sent] = gateway.requests
        assert str(sent.url) == f"{GATEWAY}/v1/chat/completions"
        assert sent.headers["authorization"] == f"Bearer {HARNESS_KEY}"
        assert token not in json.dumps(dict(sent.headers))
        assert sent.headers["x-agentcc-include-metadata"] == "true"
        assert sent.headers["anthropic-version"] == "2023-06-01"
        assert "x-agentcc-metadata" not in sent.headers
        assert json.loads(sent.content) == {"model": MODEL, "messages": []}
        assert await sync_to_async(_spent)(token) == 12_300
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_a_stream_is_relayed_and_charged_the_cost_on_its_last_event(
        self, async_client, gateway
    ):
        token = await sync_to_async(_mint)()
        # The last event arrives split across two chunks.
        parts = (_START, _STOP[:40], _STOP[40:])
        gateway.reply = _stream(*parts)

        response = await _post(
            async_client, "messages", {**_MESSAGES, "stream": True}, token=token
        )

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/event-stream")
        assert response["Cache-Control"] == "no-cache"
        assert response["X-Accel-Buffering"] == "no"
        assert await _body(response) == b"".join(parts)
        assert await sync_to_async(_spent)(token) == 4_200
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_a_stream_with_no_or_zero_cost_is_charged_its_hold(
        self, async_client, gateway
    ):
        token = await sync_to_async(_mint)()
        gateway.reply = _stream(
            _START,
            b'event: message_stop\ndata: {"type":"message_stop",'
            b'"agentcc_metadata":{"cost":0}}\n\n',
        )

        response = await _post(
            async_client, "messages", {**_MESSAGES, "stream": True}, token=token
        )
        await _body(response)

        assert await sync_to_async(_spent)(token) == HOLD
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_a_stream_cut_off_is_charged_its_hold_and_frees_its_slot(
        self, async_client, gateway
    ):
        token = await sync_to_async(_mint)()
        gateway.reply = _stream(_START, cut_off=True)

        response = await _post(
            async_client, "messages", {**_MESSAGES, "stream": True}, token=token
        )

        assert await _body(response) == _START
        assert await sync_to_async(_spent)(token) == HOLD
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_a_token_count_is_not_charged(self, async_client, gateway):
        token = await sync_to_async(_mint)()
        gateway.reply = lambda request: httpx.Response(200, json={"input_tokens": 5})

        response = await _post(
            async_client, "messages/count_tokens", _MESSAGES, token=token
        )

        assert response.status_code == 200
        assert str(gateway.requests[0].url) == f"{GATEWAY}/v1/messages/count_tokens"
        assert await sync_to_async(_spent)(token) == 0

    async def test_the_token_is_also_read_from_x_api_key(self, async_client, gateway):
        token = await sync_to_async(_mint)()

        response = await _post(
            async_client, "messages", _MESSAGES, **{"x-api-key": token}
        )

        assert response.status_code == 200
        assert len(gateway.requests) == 1

    @pytest.mark.parametrize("credential", ["none", "revoked", "gateway-key"])
    async def test_a_call_without_a_live_token_is_refused_before_the_gateway(
        self, async_client, gateway, credential
    ):
        token = await sync_to_async(_mint)()
        if credential == "revoked":
            await sync_to_async(credentials.revoke)(token)
        sent = {"none": None, "revoked": token, "gateway-key": HARNESS_KEY}[credential]

        response = await _post(async_client, "messages", _MESSAGES, token=sent)

        assert response.status_code == 401
        assert gateway.requests == []

    async def test_another_model_is_refused_before_the_gateway(
        self, async_client, gateway
    ):
        token = await sync_to_async(_mint)()

        response = await _post(
            async_client, "messages", {**_MESSAGES, "model": OTHER_MODEL}, token=token
        )

        assert response.status_code == 403
        assert json.loads(response.content)["error"] == "reading_model_not_allowed"
        assert gateway.requests == []
        assert await sync_to_async(_spent)(token) == 0

    async def test_a_call_past_the_cap_is_refused_before_the_gateway(
        self, async_client, gateway, settings
    ):
        settings.AGENT_READING_SANDBOX_SPEND_CAP_USD = "0.10"
        token = await sync_to_async(_mint)()
        gateway.reply = lambda request: httpx.Response(
            200, json={}, headers={"x-agentcc-cost": "0.08"}
        )

        first = await _post(async_client, "messages", _MESSAGES, token=token)
        second = await _post(async_client, "messages", _MESSAGES, token=token)

        assert (first.status_code, second.status_code) == (200, 402)
        assert len(gateway.requests) == 1
        assert await sync_to_async(_spent)(token) == 80_000
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_without_the_harness_key_nothing_goes_out_on_the_internal_key(
        self, async_client, gateway, monkeypatch
    ):
        token = await sync_to_async(_mint)()
        monkeypatch.delenv("AGENTCC_HARNESS_API_KEY")

        response = await _post(async_client, "messages", _MESSAGES, token=token)

        assert response.status_code == 503
        assert json.loads(response.content)["error"] == "agentcc_not_configured"
        assert gateway.requests == []
        assert await sync_to_async(_spent)(token) == 0

    async def test_an_unreachable_gateway_charges_nothing(self, async_client, gateway):
        token = await sync_to_async(_mint)()
        gateway.error = httpx.ConnectError("refused")

        response = await _post(async_client, "messages", _MESSAGES, token=token)

        assert response.status_code == 502
        assert json.loads(response.content)["error"] == (
            "reading_model_gateway_unreachable"
        )
        assert await sync_to_async(_spent)(token) == 0
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_a_sandbox_that_hangs_up_mid_stream_frees_its_slot(self, gateway):
        token = await sync_to_async(_mint)()

        async def endless():
            yield _START
            await asyncio.Future()

        gateway.reply = lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=endless()
        )
        body = json.dumps({**_MESSAGES, "stream": True}).encode()
        hung_up = asyncio.Event()
        received = 0

        async def receive():
            nonlocal received
            received += 1
            if received == 1:
                return {"type": "http.request", "body": body, "more_body": False}
            await hung_up.wait()
            return {"type": "http.disconnect"}

        relayed = []

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                relayed.append(message["body"])
                hung_up.set()

        path = f"{URL}/messages"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        await asyncio.wait_for(ASGIHandler()(scope, receive, send), timeout=30)

        assert relayed == [_START]
        assert await sync_to_async(_spent)(token) == HOLD
        assert await sync_to_async(_in_flight)(token) == 0

    async def test_a_direct_marked_token_logs_used_the_backend_route_once_across_calls(
        self, async_client, gateway, monkeypatch
    ):
        logged: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            reading_model.logger,
            "info",
            lambda event, **kw: logged.append((event, kw)),
        )
        token = await sync_to_async(_mint)(label="scan=scan-1")
        await sync_to_async(credentials.mark_direct_route)(token)
        gateway.reply = lambda request: httpx.Response(200, json={"id": "msg-1"})

        first = await _post(async_client, "messages", _MESSAGES, token=token)
        gateway.reply = _stream(_START, _STOP)
        second = await _post(
            async_client, "messages", {**_MESSAGES, "stream": True}, token=token
        )
        await _body(second)

        assert (first.status_code, second.status_code) == (200, 200)
        route_logs = [
            (event, kw)
            for event, kw in logged
            if event == "reading_model_used_backend_route"
        ]
        assert len(route_logs) == 1
        event, kw = route_logs[0]
        assert "used the backend route" in kw["detail"]
        assert "moved" not in f"{event} {json.dumps(kw)}".lower()
        assert kw["label"] == "scan=scan-1"
        assert kw["organization_id"] == ORG
        assert kw["model"] == MODEL
        assert kw["endpoint"] == "messages"
        assert token not in json.dumps(logged, default=str)
        assert HARNESS_KEY not in json.dumps(logged, default=str)

    async def test_a_direct_marked_token_logs_once_when_first_call_is_streamed(
        self, async_client, gateway, monkeypatch
    ):
        logged: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            reading_model.logger,
            "info",
            lambda event, **kw: logged.append((event, kw)),
        )
        token = await sync_to_async(_mint)(label="scan=stream-first")
        await sync_to_async(credentials.mark_direct_route)(token)
        gateway.reply = _stream(_START, _STOP)

        first = await _post(
            async_client, "messages", {**_MESSAGES, "stream": True}, token=token
        )
        await _body(first)
        gateway.reply = lambda request: httpx.Response(200, json={"id": "msg-2"})
        second = await _post(async_client, "messages", _MESSAGES, token=token)

        assert (first.status_code, second.status_code) == (200, 200)
        route_logs = [
            kw for event, kw in logged if event == "reading_model_used_backend_route"
        ]
        assert len(route_logs) == 1
        assert route_logs[0]["detail"] == "used the backend route"

    async def test_concurrent_calls_on_a_direct_marked_token_log_once(
        self, async_client, gateway, monkeypatch
    ):
        logged: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            reading_model.logger,
            "info",
            lambda event, **kw: logged.append((event, kw)),
        )
        token = await sync_to_async(_mint)(label="scan=concurrent-1")
        await sync_to_async(credentials.mark_direct_route)(token)
        gateway.reply = lambda request: httpx.Response(200, json={"id": "msg-c"})

        responses = await asyncio.gather(
            *(_post(async_client, "messages", _MESSAGES, token=token) for _ in range(4))
        )

        assert [r.status_code for r in responses] == [200, 200, 200, 200]
        route_logs = [
            kw for event, kw in logged if event == "reading_model_used_backend_route"
        ]
        assert len(route_logs) == 1
        assert route_logs[0]["detail"] == "used the backend route"

    async def test_an_unmarked_token_does_not_log_used_the_backend_route(
        self, async_client, gateway, monkeypatch
    ):
        logged: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            reading_model.logger,
            "info",
            lambda event, **kw: logged.append((event, kw)),
        )
        token = await sync_to_async(_mint)(label="scan=unmarked-1")

        response = await _post(async_client, "messages", _MESSAGES, token=token)

        assert response.status_code == 200
        assert not [
            event
            for event, _kw in logged
            if event == "reading_model_used_backend_route"
        ]

    async def test_a_disallowed_model_does_not_consume_the_one_shot_backend_route_log(
        self, async_client, gateway, monkeypatch
    ):
        logged: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            reading_model.logger,
            "info",
            lambda event, **kw: logged.append((event, kw)),
        )
        token = await sync_to_async(_mint)(label="scan=other-model")
        await sync_to_async(credentials.mark_direct_route)(token)

        refused = await _post(
            async_client, "messages", {**_MESSAGES, "model": OTHER_MODEL}, token=token
        )
        assert refused.status_code == 403
        assert not [
            event
            for event, _kw in logged
            if event == "reading_model_used_backend_route"
        ]

        allowed = await _post(async_client, "messages", _MESSAGES, token=token)
        assert allowed.status_code == 200
        route_logs = [
            kw for event, kw in logged if event == "reading_model_used_backend_route"
        ]
        assert len(route_logs) == 1

    async def test_a_direct_marked_token_still_logs_once_if_upstream_is_unreachable(
        self, async_client, gateway, monkeypatch
    ):
        logged: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            reading_model.logger,
            "info",
            lambda event, **kw: logged.append((event, kw)),
        )
        token = await sync_to_async(_mint)(label="scan=unreachable")
        await sync_to_async(credentials.mark_direct_route)(token)
        gateway.error = httpx.ConnectError("refused")

        first = await _post(async_client, "messages", _MESSAGES, token=token)
        second = await _post(async_client, "messages", _MESSAGES, token=token)

        assert (first.status_code, second.status_code) == (502, 502)
        route_logs = [
            kw for event, kw in logged if event == "reading_model_used_backend_route"
        ]
        assert len(route_logs) == 1

    async def test_revoke_clears_both_direct_route_mark_and_logged_keys(
        self, async_client, gateway
    ):
        token = await sync_to_async(_mint)(label="scan=revoke-both")
        await sync_to_async(credentials.mark_direct_route)(token)
        digest = credentials._digest(token)
        assert (
            await sync_to_async(cache.get)(credentials._direct_route_key(digest)) == 1
        )

        response = await _post(async_client, "messages", _MESSAGES, token=token)
        assert response.status_code == 200
        assert (
            await sync_to_async(cache.get)(
                credentials._direct_route_fallback_logged_key(digest)
            )
            == 1
        )

        await sync_to_async(credentials.revoke)(token)
        assert (
            await sync_to_async(cache.get)(credentials._direct_route_key(digest))
            is None
        )
        assert (
            await sync_to_async(cache.get)(
                credentials._direct_route_fallback_logged_key(digest)
            )
            is None
        )
