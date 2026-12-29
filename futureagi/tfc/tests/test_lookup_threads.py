"""A worker loop's address lookups run on threads of their own.

The send tests (``tfc/temporal/tests/test_live_update_send_full_pool.py``) show
what this is for; these pin the helper and the three places a worker starts.
"""

import ast
import asyncio
import concurrent.futures
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tfc.temporal import embedded
from tfc.temporal.common import lookup_threads, worker

pytestmark = pytest.mark.unit

ANSWER = [("answer",)]
SOURCE_ROOT = Path(__file__).resolve().parents[2]


class _Resolver:
    """Stands in for the name server: records who asked, and can be held."""

    def __init__(self):
        self.calls = []
        self.threads = []
        self.release = threading.Event()
        self.release.set()

    def __call__(self, host, port, family=0, type=0, proto=0, flags=0):
        self.calls.append((host, port, family, type, proto, flags))
        self.threads.append(threading.current_thread())
        self.release.wait(10)
        return ANSWER


@pytest.fixture
def resolver(monkeypatch):
    fake = _Resolver()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    yield fake
    fake.release.set()


@pytest.fixture
def pools(monkeypatch):
    """The lookup pools the helper makes."""
    made = []

    def make(*args, **kwargs):
        made.append(concurrent.futures.ThreadPoolExecutor(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(lookup_threads, "ThreadPoolExecutor", make)
    return made


@pytest.fixture
def log(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(lookup_threads, "logger", fake)
    return fake


def _run(main):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(main(loop))
    finally:
        loop.close()


def _on_lookup_thread(thread_name):
    return thread_name.startswith(lookup_threads.THREAD_NAME_PREFIX)


@pytest.mark.parametrize("helper_first", [True, False])
def test_lookups_run_on_their_own_threads_whoever_sets_the_shared_pool(
    resolver, helper_first
):
    async def main(loop):
        shared = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="jobs")
        steps = [
            lambda: lookup_threads.give_lookups_own_threads(loop),
            lambda: loop.set_default_executor(shared),
        ]
        for step in steps if helper_first else reversed(steps):
            step()
        busy = threading.Event()
        # Every shared thread is taken.
        holding = loop.run_in_executor(None, busy.wait, 10)
        try:
            return await asyncio.wait_for(
                loop.getaddrinfo("redis", 6379, family=1, type=2, proto=3, flags=4), 2
            )
        finally:
            busy.set()
            await holding

    assert _run(main) == ANSWER
    assert resolver.calls == [("redis", 6379, 1, 2, 3, 4)]
    assert _on_lookup_thread(resolver.threads[0].name)


def test_the_resolver_is_read_on_each_lookup(monkeypatch):
    later = _Resolver()

    async def main(loop):
        lookup_threads.give_lookups_own_threads(loop)
        monkeypatch.setattr(socket, "getaddrinfo", later)
        return await loop.getaddrinfo("redis", 6379)

    assert _run(main) == ANSWER
    assert _on_lookup_thread(later.threads[0].name)


def test_a_debug_loop_keeps_its_logged_lookup(monkeypatch):
    async def main(loop):
        monkeypatch.setattr(
            loop,
            "_getaddrinfo_debug",
            lambda *_args: threading.current_thread().name,
        )
        lookup_threads.give_lookups_own_threads(loop)
        loop.set_debug(True)
        return await loop.getaddrinfo("redis", 6379)

    assert _on_lookup_thread(_run(main))


def test_a_second_call_changes_nothing(pools):
    loop = asyncio.new_event_loop()
    lookup_threads.give_lookups_own_threads(loop)
    first = (loop.getaddrinfo, loop.close)

    lookup_threads.give_lookups_own_threads(loop)

    assert len(pools) == 1
    assert (loop.getaddrinfo, loop.close) == first
    assert lookup_threads.has_own_lookup_threads(loop)
    loop.close()


def test_a_loop_of_another_kind_is_left_alone_and_reported(log):
    class _OtherLoop:
        """What uvloop looks like from here: not an asyncio.BaseEventLoop."""

        async def getaddrinfo(self, host, port):
            return None

        def close(self):
            return None

    loop = _OtherLoop()

    lookup_threads.give_lookups_own_threads(loop)

    log.error.assert_called_once()
    assert log.error.call_args.kwargs["loop_type"].endswith("_OtherLoop")
    assert vars(loop) == {}


@pytest.mark.parametrize("refused", ["getaddrinfo", "close"])
def test_a_loop_that_refuses_a_replacement_keeps_neither(refused, pools, log):
    class _Refusing(asyncio.SelectorEventLoop):
        def __setattr__(self, name, value):
            if name == refused:
                raise AttributeError(f"{name} is read-only")
            super().__setattr__(name, value)

    loop = _Refusing()

    lookup_threads.give_lookups_own_threads(loop)

    log.error.assert_called_once()
    assert len(pools) == 1 and pools[0]._shutdown
    assert "getaddrinfo" not in vars(loop) and "close" not in vars(loop)
    loop.close()


def test_a_refusal_puts_back_a_wrapper_that_was_already_there(log):
    class _Refusing(asyncio.SelectorEventLoop):
        def __setattr__(self, name, value):
            if name == "close":
                raise AttributeError("close is read-only")
            super().__setattr__(name, value)

    loop = _Refusing()

    async def earlier(host, port, **_kwargs):
        return ANSWER

    loop.getaddrinfo = earlier

    lookup_threads.give_lookups_own_threads(loop)

    log.error.assert_called_once()
    assert loop.getaddrinfo is earlier
    loop.close()


def test_a_wrapper_put_around_close_still_shuts_the_lookup_pool(pools):
    """What the Redis layer does to a loop's close on its first send."""
    loop = asyncio.new_event_loop()
    lookup_threads.give_lookups_own_threads(loop)
    ours = loop.close
    wrapped = []

    def around():
        wrapped.append(True)
        loop.close = ours
        loop.close()

    loop.close = around

    loop.close()
    loop.close()

    assert wrapped == [True]
    assert len(pools) == 1 and pools[0]._shutdown
    assert "getaddrinfo" not in vars(loop) and "close" not in vars(loop)


def test_close_does_not_wait_for_a_stuck_lookup(resolver, pools):
    resolver.release.clear()
    loop = asyncio.new_event_loop()
    lookup_threads.give_lookups_own_threads(loop)

    async def start_a_lookup_and_give_up():
        lookup = asyncio.ensure_future(loop.getaddrinfo("redis", 6379))
        while not resolver.calls:
            await asyncio.sleep(0.01)
        lookup.cancel()

    loop.run_until_complete(start_a_lookup_and_give_up())
    started = time.monotonic()

    loop.close()

    # The resolver is held for 10 s.
    assert time.monotonic() - started < 5
    assert len(pools) == 1 and pools[0]._shutdown
    assert "getaddrinfo" not in vars(loop) and "close" not in vars(loop)
    resolver.release.set()
    resolver.threads[0].join(5)
    assert not resolver.threads[0].is_alive()


def test_a_refused_close_leaves_lookups_working(resolver):
    async def main(loop):
        lookup_threads.give_lookups_own_threads(loop)
        with pytest.raises(RuntimeError, match="running"):
            loop.close()
        return await loop.getaddrinfo("redis", 6379)

    assert _run(main) == ANSWER
    assert _on_lookup_thread(resolver.threads[0].name)


def test_a_caller_that_gives_up_drops_its_queued_lookup(resolver, monkeypatch):
    monkeypatch.setattr(
        lookup_threads,
        "ThreadPoolExecutor",
        lambda **kwargs: concurrent.futures.ThreadPoolExecutor(1, **kwargs),
    )

    async def main(loop):
        lookup_threads.give_lookups_own_threads(loop)
        resolver.release.clear()
        stuck = asyncio.ensure_future(loop.getaddrinfo("slow", 1))
        # The one lookup thread must hold "slow" before the next lookup is asked
        # for: from Python 3.12, wait_for starts it without yielding first.
        async with asyncio.timeout(5):
            while not resolver.calls:
                await asyncio.sleep(0.01)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(loop.getaddrinfo("given-up", 2), 0.2)
        resolver.release.set()
        await stuck
        await loop.getaddrinfo("next", 3)

    _run(main)

    assert [call[0] for call in resolver.calls] == ["slow", "next"]


def test_the_standalone_worker_loop_gets_lookup_threads(monkeypatch):
    seen = []

    async def supervise(_self):
        loop = asyncio.get_running_loop()
        seen.append(lookup_threads.has_own_lookup_threads(loop))

    monkeypatch.setattr(embedded.EmbeddedTemporalWorker, "_supervise", supervise)
    monkeypatch.delenv("FI_EMBEDDED_ACTIVITY_THREADS", raising=False)
    # On its own thread, as in the server: it sets that thread's event loop.
    runner = threading.Thread(target=embedded.EmbeddedTemporalWorker()._thread_main)
    runner.start()
    runner.join(10)

    assert seen == [True]


def test_run_worker_gives_its_loop_lookup_threads(monkeypatch):
    seen = []

    class _Worker:
        def __init__(self, **_kwargs):
            pass

        async def run(self):
            loop = asyncio.get_running_loop()
            seen.append(lookup_threads.has_own_lookup_threads(loop))

    async def get_client():
        return object()

    # run_worker switches litellm's logging worker off for the whole process.
    monkeypatch.setitem(sys.modules, "litellm.litellm_core_utils.logging_worker", None)
    monkeypatch.setattr(worker, "Worker", _Worker)
    monkeypatch.setattr(worker, "get_client", get_client)
    monkeypatch.setattr(worker, "get_workflows_for_queue", lambda _queue: [])
    monkeypatch.setattr(worker, "get_activities_for_queue", lambda _queue: [])
    monkeypatch.setattr(worker, "configure_sentry_for_temporal", lambda **_kw: None)
    monkeypatch.setattr("tfc.logging.temporal.configure_temporal_logging", lambda: None)
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)

    asyncio.run(worker.run_worker("default", skip_otel_init=True))

    assert seen == [True]


def _calls(tree):
    return [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]


def _builds_a_temporal_worker(tree):
    """Whether the code calls temporalio's Worker, under whatever name."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "temporalio.worker":
            names |= {a.asname or a.name for a in node.names if a.name == "Worker"}
        elif isinstance(node, ast.ImportFrom) and node.module == "temporalio":
            names |= {
                f"{a.asname or a.name}.Worker" for a in node.names if a.name == "worker"
            }
        elif isinstance(node, ast.Import):
            names |= {
                f"{a.asname or a.name}.Worker"
                for a in node.names
                if a.name == "temporalio.worker"
            }
    return bool(names.intersection(_calls(tree)))


@pytest.mark.parametrize(
    ("source", "builds"),
    [
        ("from temporalio.worker import Worker\nWorker()", True),
        ("from temporalio.worker import Worker as W\nW()", True),
        ("from temporalio import worker\nworker.Worker()", True),
        ("import temporalio.worker\ntemporalio.worker.Worker()", True),
        ("import temporalio.worker as tw\ntw.Worker()", True),
        ('"""\nfrom temporalio.worker import Worker\nWorker()\n"""', False),
        ("from temporalio.worker import Worker\nisinstance(1, Worker)", False),
    ],
)
def test_the_worker_search_sees_each_way_of_naming_it(source, builds):
    assert _builds_a_temporal_worker(ast.parse(source)) is builds


def test_every_product_file_that_builds_a_worker_gives_its_loop_lookup_threads():
    skipped = {"tests", "e2e", "venv", "node_modules"}
    builders, missing = set(), []
    for path in SOURCE_ROOT.rglob("*.py"):
        relative = path.relative_to(SOURCE_ROOT)
        if relative.name.startswith("test_") or any(
            part.startswith(".") or part in skipped for part in relative.parts
        ):
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        if "temporalio" not in source:
            continue
        tree = ast.parse(source)
        if not _builds_a_temporal_worker(tree):
            continue
        builders.add(relative.as_posix())
        if not any(call.endswith("give_lookups_own_threads") for call in _calls(tree)):
            missing.append(relative.as_posix())

    assert builders >= {
        "tfc/management/commands/start_temporal_worker.py",
        "tfc/temporal/common/worker.py",
        "tfc/temporal/embedded.py",
    }
    assert missing == []
