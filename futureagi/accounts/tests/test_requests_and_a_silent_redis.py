"""A Redis that takes connections and does not answer does not hold a request."""

import asyncio
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
import redis
from asgiref.sync import async_to_sync
from django.urls import get_resolver

from accounts.tests.test_key_cache_publish_timeout import SilentRedis
from tfc.utils import request_redis
from tfc.utils.request_redis import RequestRedis

LIMIT = 0.3
# Without a limit the stand-in lets a caller go after 8 seconds.
SOON = 2.0


@pytest.fixture
def silent(settings):
    server = SilentRedis().start()
    settings.REDIS_URL = server.url
    settings.REDIS_CACHE_SOCKET_CONNECT_TIMEOUT_SECONDS = LIMIT
    settings.REDIS_CACHE_SOCKET_TIMEOUT_SECONDS = LIMIT
    yield server
    server.close()


@pytest.fixture
def usage(silent, monkeypatch):
    """The Redis clients of the usage package, as a web process makes them."""
    emitter = pytest.importorskip("ee.usage.services.emitter")
    monkeypatch.setattr(request_redis, "_answers_requests", True)
    monkeypatch.setattr(emitter, "_redis_client", None)
    emitter._get_request_redis_for_url.cache_clear()
    yield emitter
    emitter._get_request_redis_for_url.cache_clear()


def _seconds(call):
    started = time.monotonic()
    result = call()
    return result, time.monotonic() - started


def test_a_command_gives_up_and_the_next_ones_do_not_wait(silent):
    client = RequestRedis.at(f"{silent.url}?socket_timeout=30")

    def ask():
        with pytest.raises(redis.TimeoutError):
            client.incr("counter")

    for _ in range(2):
        assert LIMIT <= _seconds(ask)[1] < SOON
    assert _seconds(lambda: [ask() for _ in range(20)])[1] < LIMIT
    client._silent_until = 0.0  # the moment has passed: it asks again, once
    assert _seconds(ask)[1] >= LIMIT
    assert _seconds(lambda: [ask() for _ in range(20)])[1] < LIMIT


def test_many_who_ask_in_one_silent_moment_do_not_stop_the_next(silent, monkeypatch):
    client = RequestRedis.at(silent.url)

    def ask(_number):
        with pytest.raises(redis.TimeoutError):
            client.get("key")

    with ThreadPoolExecutor(5) as together:
        list(together.map(ask, range(5)))
    monkeypatch.setattr(redis.Redis, "execute_command", lambda *_a, **_o: "back")
    assert client.get("key") == "back"


def test_one_slow_answer_does_not_stop_the_next_commands(silent, monkeypatch):
    client = RequestRedis.at(silent.url)
    answers = iter(["slow", "one", "slow", "two", "slow", "slow"])

    def answer(*_args, **_options):
        said = next(answers)
        if said == "slow":
            raise redis.TimeoutError("slow")
        return said

    monkeypatch.setattr(redis.Redis, "execute_command", answer)
    heard = []
    for _ in range(7):
        try:
            heard.append(client.get("key"))
        except redis.TimeoutError as error:
            heard.append(str(error))
    assert heard == [
        *["slow", "one", "slow", "two", "slow", "slow"],
        "Redis gave no answer a moment ago",
    ]


def test_a_broken_connection_is_made_once_more_and_a_silent_one_is_not(silent):
    retry = RequestRedis.at(silent.url).connection_pool.connection_kwargs["retry"]
    for error, tries in ((redis.ConnectionError, 2), (redis.TimeoutError, 1)):
        asked = []

        def ask(asked=asked, error=error):
            asked.append(1)
            raise error("no")

        with pytest.raises(error):
            retry.call_with_retry(ask, lambda _: None)
        assert len(asked) == tries


def test_a_command_that_says_how_long_it_waits_is_not_cut_short(silent, monkeypatch):
    client = RequestRedis.at(silent.url)
    asked = []
    monkeypatch.setattr(
        client._patient, "execute_command", lambda *args, **_: asked.append(args)
    )
    client.xreadgroup("workers", "one", {"usage:events": ">"}, block=2000)
    assert asked[0][0] == "XREADGROUP"
    limits = client._patient.connection_pool.connection_kwargs
    assert limits.get("socket_timeout") is None


def test_only_a_web_process_limits_the_wait(usage, monkeypatch):
    # Credit/budget/limit checks use get_redis(), which stays unlimited even in a web process.
    assert not isinstance(usage.get_redis(), RequestRedis)
    # Ordinary request look-ups, caches, and rate limits use get_request_redis().
    assert isinstance(usage.get_request_redis(), RequestRedis)
    monkeypatch.setattr(usage, "_redis_client", None)
    usage._get_request_redis_for_url.cache_clear()
    monkeypatch.setattr(request_redis, "_answers_requests", False)
    assert not isinstance(usage.get_request_redis(), RequestRedis)
    assert not isinstance(usage.get_redis(), RequestRedis)


@pytest.mark.django_db
def test_a_signed_in_request_is_answered(signed_in_client, silent, usage):
    # The first request of a process loads the views, which is not timed here.
    assert get_resolver().url_patterns
    response, seconds = _seconds(lambda: signed_in_client.get("/accounts/user-info/"))
    assert response.status_code == 200
    assert silent._conns, "the request did not ask the silent Redis"
    assert seconds < 2 * SOON


def test_the_live_updates_give_up_and_a_reader_waits(silent):
    from tfc.channel_layers import TimeLimitedRedisChannelLayer

    layer = TimeLimitedRedisChannelLayer(hosts=[silent.url])

    def send():
        with pytest.raises(redis.TimeoutError):
            async_to_sync(layer.group_send)("group", {"type": "changed"})

    assert _seconds(send)[1] < SOON

    async def read():
        channel = await layer.new_channel()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(layer.receive(channel), SOON)

    async_to_sync(read)()


@pytest.mark.parametrize("known", [True, False], ids=["with-an-id", "without-an-id"])
def test_a_use_that_redis_does_not_take_is_kept_or_reported(
    usage, settings, monkeypatch, known
):
    """The request goes on. What can be counted once however often it is sent waits
    for Redis; the rest raises the alarm for lost usage."""
    settings.USAGE_EVENTS_ENABLED = True
    monkeypatch.setattr(usage, "STREAM_TIMEOUT_SECONDS", LIMIT)
    monkeypatch.setattr(usage, "_consumer_started", True)
    unsent = usage.UnsentUsage(first_wait=30, longest_wait=30)
    monkeypatch.setattr(usage, "_unsent", unsent)
    alarms = []
    monkeypatch.setattr(
        usage, "capture_message", lambda name, **said: alarms.append((name, said))
    )
    usage._get_stream_redis.cache_clear()
    event = usage.UsageEvent(
        org_id="one",
        event_type="gateway_request",
        amount=1,
        **({"event_id": str(uuid.uuid4())} if known else {}),
    )
    try:
        assert _seconds(lambda: usage.emit(event))[1] < SOON
        assert len(unsent._waiting) == known
        [(name, said)] = alarms
        assert name == "usage_event_emit_failed"
        assert said["context"]["billing"] == {
            "org_id": "one",
            "amount": 1,
            "kept": known,
        }
    finally:
        usage._get_stream_redis.cache_clear()
        unsent.forget()


class _PausingRedisProxy:
    """TCP proxy to a real Redis that can hold traffic silently for a window."""

    def __init__(self, target_url: str):
        parsed = urlparse(target_url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 6379
        self._db = (parsed.path or "/0").lstrip("/") or "0"
        self._flowing = threading.Event()
        self._flowing.set()
        self._closed = False
        self._conns: list[socket.socket] = []
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self.url = f"redis://127.0.0.1:{self.port}/{self._db}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._closed:
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection((self._host, self._port), timeout=5)
            except OSError:
                client.close()
                continue
            self._conns.extend((client, upstream))
            threading.Thread(
                target=self._pump, args=(client, upstream), daemon=True
            ).start()
            threading.Thread(
                target=self._pump, args=(upstream, client), daemon=True
            ).start()

    def _pump(self, src_sock: socket.socket, dst_sock: socket.socket) -> None:
        try:
            while not self._closed:
                data = src_sock.recv(65536)
                if not data:
                    break
                self._flowing.wait()
                if self._closed:
                    break
                dst_sock.sendall(data)
        except OSError:
            pass
        for sock in (src_sock, dst_sock):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    @property
    def silent(self) -> bool:
        return not self._flowing.is_set()

    @silent.setter
    def silent(self, value: bool) -> None:
        if value:
            self._flowing.clear()
        else:
            self._flowing.set()

    def pause_for(self, seconds: float) -> threading.Timer:
        self.silent = True
        timer = threading.Timer(seconds, setattr, args=(self, "silent", False))
        timer.daemon = True
        timer.start()
        return timer

    def close(self) -> None:
        self._closed = True
        self._flowing.set()
        try:
            self._srv.close()
        except OSError:
            pass
        for sock in self._conns:
            try:
                sock.close()
            except OSError:
                pass


def _minimal_billing_config():
    from ee.usage.schemas.billing_config import DimensionConfig

    dims = {
        "ai_credits": DimensionConfig(
            display_name="AI Credits",
            native_unit="credits",
            display_unit="credits",
            native_to_display_divisor=1,
            aggregation="sum",
        ),
        "falcon_ai_chat": DimensionConfig(
            display_name="Falcon AI",
            native_unit="chats",
            display_unit="chats",
            native_to_display_divisor=1,
            aggregation="sum",
        ),
    }
    call_types = {
        "turing_large_evaluator": SimpleNamespace(dimension="ai_credits", per_call=1),
        "falcon_ai_chat": SimpleNamespace(dimension="falcon_ai_chat", per_call=1),
    }
    plans = {
        "free": SimpleNamespace(usage_caps="hard"),
        "payg": SimpleNamespace(usage_caps="soft"),
    }
    allowances = {("ai_credits", "free"): 100, ("falcon_ai_chat", "free"): 100}
    return SimpleNamespace(
        get_dimension=dims.__getitem__,
        get_call_type=call_types.__getitem__,
        get_plan=plans.__getitem__,
        get_free_allowance=lambda dim, plan: allowances.get((dim, plan)),
        get_free_allowance_or_none=lambda dim, plan: allowances.get((dim, plan)),
    )


@pytest.fixture
def pausing_redis(settings, monkeypatch):
    """Real Redis behind a proxy that can go silent longer than LIMIT."""
    emitter = pytest.importorskip("ee.usage.services.emitter")
    metering = pytest.importorskip("ee.usage.services.metering")
    real_url = settings.REDIS_URL
    proxy = _PausingRedisProxy(real_url)
    direct = redis.Redis.from_url(real_url, decode_responses=True)
    settings.REDIS_URL = proxy.url
    settings.REDIS_CACHE_SOCKET_CONNECT_TIMEOUT_SECONDS = LIMIT
    settings.REDIS_CACHE_SOCKET_TIMEOUT_SECONDS = LIMIT
    monkeypatch.setattr(request_redis, "_answers_requests", True)
    monkeypatch.setattr(emitter, "_redis_client", None)
    emitter._get_request_redis_for_url.cache_clear()
    monkeypatch.setattr(metering, "_lua_sha", None)
    try:
        yield proxy, direct, emitter, metering
    finally:
        emitter._get_request_redis_for_url.cache_clear()
        proxy.close()


def test_credit_and_budget_pause_checks_wait_instead_of_refusing_when_redis_is_silent(
    pausing_redis,
):
    proxy, direct, _emitter, metering = pausing_redis
    open_org = f"open-{uuid.uuid4().hex[:8]}"
    paused_org = f"paused-{uuid.uuid4().hex[:8]}"
    pause_key = f"pause:{paused_org}:ai_credits"
    direct.set(pause_key, datetime.now(UTC).strftime("%Y-%m"), ex=60)
    try:
        silence = 2.5 * LIMIT  # > 2 * LIMIT: RequestRedis would time out and pause
        timer = proxy.pause_for(silence)
        try:
            started = time.monotonic()

            def ask(org_id: str):
                return metering._budget_pause_refusal(org_id, "ai_credits")

            with ThreadPoolExecutor(5) as pool:
                futures = [pool.submit(ask, open_org) for _ in range(4)]
                paused_future = pool.submit(ask, paused_org)
                open_results = [f.result() for f in futures]
                paused_result = paused_future.result()
            elapsed = time.monotonic() - started
        finally:
            timer.cancel()
            proxy.silent = False

        assert all(res is None for res in open_results), open_results
        assert paused_result is not None
        assert paused_result.allowed is False
        assert paused_result.error_code == "BUDGET_PAUSED"
        assert elapsed >= silence * 0.8
    finally:
        direct.delete(pause_key)


@pytest.mark.django_db
def test_spend_limit_budget_check_waits_through_a_brief_redis_silence(
    pausing_redis, organization, monkeypatch
):
    from ee.usage.models.usage import UsageBudget
    from ee.usage.services import budgets

    proxy, direct, _emitter, metering = pausing_redis
    cfg = _minimal_billing_config()
    monkeypatch.setattr(budgets.BillingConfig, "get", classmethod(lambda cls: cfg))
    org_id = str(organization.id)
    UsageBudget.objects.create(
        organization=organization,
        name="AI credits cap",
        scope="ai_credits",
        action="pause",
        threshold_value=Decimal("10"),
        is_active=True,
    )
    usage_key = f"usage:{org_id}:ai_credits:{metering._get_current_period()}"
    direct.set(usage_key, "5", ex=60)
    try:
        silence = 2.5 * LIMIT
        timer = proxy.pause_for(silence)
        try:
            res, elapsed = _seconds(
                lambda: budgets.pause_budget_refusal(org_id, "ai_credits", 1.0)
            )
        finally:
            timer.cancel()
            proxy.silent = False

        assert res is None
        assert elapsed >= silence * 0.8

        direct.set(usage_key, "10", ex=60)
        timer = proxy.pause_for(silence)
        try:
            over = budgets.pause_budget_refusal(org_id, "ai_credits", 1.0)
        finally:
            timer.cancel()
            proxy.silent = False

        assert over is not None
        assert over.allowed is False
        assert over.error_code == budgets.BUDGET_LIMIT
    finally:
        direct.delete(usage_key)


@pytest.mark.django_db
def test_free_tier_limit_and_falcon_budget_check_wait_instead_of_refusing(
    pausing_redis, organization, monkeypatch
):
    from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier
    from ee.usage.schemas.event_types import BillingEventType

    proxy, direct, _emitter, metering = pausing_redis
    cfg = _minimal_billing_config()
    monkeypatch.setattr(metering.BillingConfig, "get", classmethod(lambda cls: cfg))
    org_id = str(organization.id)
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    sub, _ = OrganizationSubscription.objects.update_or_create(
        organization=organization,
        defaults={"subscription_tier": tier, "plan": "free"},
    )
    period = metering._get_current_period()
    usage_key = f"usage:{org_id}:ai_credits:{period}"
    direct.delete(usage_key, f"plan:{org_id}", f"billing_status:{org_id}")

    try:
        # 1. Hard-cap free-tier limit check (budget pause + Lua quota check) waits, never refuses wrongly.
        silence = 2.5 * LIMIT
        timer = proxy.pause_for(silence)
        try:
            free_res, elapsed = _seconds(
                lambda: metering.check_usage(org_id, "turing_large_evaluator")
            )
        finally:
            timer.cancel()
            proxy.silent = False

        assert free_res.allowed is True, free_res
        assert elapsed >= silence * 0.8

        # 2. Falcon AI pre-check and per-iteration budget check wait instead of refusing.
        sub.plan = "payg"
        sub.save(update_fields=["plan"])
        direct.delete(f"plan:{org_id}")

        timer = proxy.pause_for(silence)
        try:
            falcon_res, falcon_elapsed = _seconds(
                lambda: metering.check_usage(org_id, BillingEventType.FALCON_AI_CHAT)
            )
        finally:
            timer.cancel()
            proxy.silent = False

        assert falcon_res.allowed is True, falcon_res
        assert falcon_elapsed >= silence * 0.8
    finally:
        direct.delete(usage_key, f"plan:{org_id}", f"billing_status:{org_id}")


@pytest.mark.django_db
def test_ordinary_lookups_and_rate_limits_keep_short_timeout_while_redis_hangs(
    silent, usage, organization
):
    from ee.usage.services.entitlements import Entitlements
    from ee.usage.services.metering import get_cached_plan
    from ee.usage.services.rate_limiter import RateLimiter

    org_id = str(organization.id)
    rl_res, rl_secs = _seconds(lambda: RateLimiter.check(org_id, "api"))
    assert rl_res.allowed is True
    assert rl_secs < SOON

    _plan, plan_secs = _seconds(lambda: get_cached_plan(org_id))
    assert plan_secs < SOON

    _has, ent_secs = _seconds(lambda: Entitlements.has_feature(org_id, "has_voice_sim"))
    assert ent_secs < SOON
    assert silent._conns, "lookups did not contact the silent Redis"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_falcon_consumer_budget_recheck_waits_through_redis_silence(
    pausing_redis, user, organization, workspace, monkeypatch
):
    from unittest.mock import MagicMock, patch

    from asgiref.sync import sync_to_async
    from channels.layers import InMemoryChannelLayer

    from ee.falcon_ai.models import Conversation
    from ee.falcon_ai.stream_buffer import StreamBuffer
    from ee.falcon_ai.tests.test_reconnect_replay_and_stop import _make_consumer
    from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier

    proxy, direct, _emitter, metering = pausing_redis
    cfg = _minimal_billing_config()
    monkeypatch.setattr(metering.BillingConfig, "get", classmethod(lambda cls: cfg))
    monkeypatch.setattr("ee.falcon_ai.stream_buffer.REDIS_URL", proxy.url)
    monkeypatch.setattr(StreamBuffer, "_pool", None)

    def _setup_db():
        tier, _ = SubscriptionTier.objects.get_or_create(
            name="free", defaults={"wallet_refill_amount": 0}
        )
        OrganizationSubscription.objects.update_or_create(
            organization=organization,
            defaults={"subscription_tier": tier, "plan": "payg"},
        )
        return Conversation.objects.create(
            organization=organization, workspace=workspace, user=user, title="silence"
        )

    conversation = await sync_to_async(_setup_db)()
    org_id = str(organization.id)
    direct.delete(f"plan:{org_id}", f"billing_status:{org_id}")

    consumer, sent = _make_consumer(
        user=user,
        organization=organization,
        workspace=workspace,
        channel_layer=InMemoryChannelLayer(),
        channel_name="chan-silence",
    )
    recheck_results = []

    class _TwoStepAgent:
        def __init__(self, *, usage_check=None, **_kwargs):
            self.usage_check = usage_check
            self.partial_content = ""
            self.partial_tool_calls = []
            self.model_used = "test-model"
            self.mode = "chat"
            self.total_input_tokens = 0
            self.total_output_tokens = 0
            self.llm_client = MagicMock(_gateway_cost=0.0)

        async def run(self, *, send_callback, **_kwargs):
            await send_callback(
                {"type": "text_delta", "data": {"message_id": "m1", "delta": "part-1 "}}
            )
            # Pause Redis longer than LIMIT right before the per-iteration budget recheck.
            timer = proxy.pause_for(2.5 * LIMIT)
            try:
                res = await self.usage_check()
                recheck_results.append(res)
            finally:
                timer.cancel()
                proxy.silent = False
            await send_callback(
                {"type": "text_delta", "data": {"message_id": "m1", "delta": "part-2"}}
            )
            return {
                "id": "m1",
                "content": "part-1 part-2",
                "mode": "chat",
                "tool_calls": [],
            }

    # Also pause Redis longer than LIMIT before the pre-check inside _run_agent.
    pre_timer = proxy.pause_for(2.5 * LIMIT)
    try:
        with patch("ee.falcon_ai.consumers.AgentLoop", _TwoStepAgent):
            await consumer._run_agent(str(conversation.id), "hello", "chat")
    finally:
        pre_timer.cancel()
        proxy.silent = False
        direct.delete(f"plan:{org_id}", f"billing_status:{org_id}")

    assert len(recheck_results) == 1
    assert recheck_results[0].allowed is True, recheck_results[0]
    assert any(event.get("type") == "done" for event in sent), sent
    assert not any(event.get("type") == "error" for event in sent), sent


def test_request_redis_routes_only_blocking_commands_to_patient_client():
    from unittest.mock import MagicMock, patch

    client = RequestRedis.at("redis://127.0.0.1:6379/0")
    patient = MagicMock()
    client._patient = patient

    # A key or value equal to "BLOCK" on a normal command must stay bounded.
    with patch.object(redis.Redis, "execute_command", return_value="OK") as bounded:
        assert client.execute_command("SET", "flag", "BLOCK") == "OK"
    bounded.assert_called_once_with("SET", "flag", "BLOCK")
    patient.execute_command.assert_not_called()

    # Blocking commands (and XREAD with BLOCK) route to the patient client.
    patient.execute_command.return_value = ("q", "v")
    assert client.execute_command("BLPOP", "q", 5) == ("q", "v")
    assert client.execute_command("XREAD", "BLOCK", 1000, "STREAMS", "s", "0") == (
        "q",
        "v",
    )
    assert patient.execute_command.call_count == 2


def test_request_redis_wait_counter_is_guarded_across_threads():
    client = RequestRedis.at("redis://127.0.0.1:6379/0")
    barrier = threading.Barrier(8)
    shared_begun = time.monotonic()

    def worker():
        barrier.wait()
        client._gave_no_answer(shared_begun)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Concurrent threads waiting in the same moment count once, without
    # tripping the silence threshold.
    assert client._waits == 1
    assert client._silent_until == 0.0
