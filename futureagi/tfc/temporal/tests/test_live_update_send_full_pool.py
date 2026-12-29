"""A live update sent while every job thread is sending one still goes out.

A worker's job threads send through ``async_to_sync(layer.group_send)``, which
puts the send back on the worker's loop, and a send that opens a Redis
connection looks the host up with ``loop.getaddrinfo``. If the lookup needs one
of the job threads, and they are all waiting on a send, none can start.
"""

import asyncio
import ipaddress
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.conf import settings
from django.test import override_settings

from simulate.utils import websocket_notifications
from tfc.temporal import embedded
from tfc.temporal.common import activity_pools, lookup_threads

pytestmark = pytest.mark.integration

WAIT_SECONDS = 15


# Each setup gives a worker loop its threads the way one real worker does, the
# lookup threads in the same order as that worker gives them. It returns how the
# worker runs one activity whose body goes to a job thread, and what to shut
# down afterwards.


def _unlisted_activity(loop, threads, release):
    """start_temporal_worker, activities with no pool of their own."""
    lookup_threads.give_lookups_own_threads(loop)
    activity_pools.install(loop, specs={}, default_max_workers=threads)

    async def activity(body):
        await body()

    return activity, []


def _listed_activity(loop, threads, release):
    """start_temporal_worker, activities with their own pool while others hold
    every shared thread."""
    lookup_threads.give_lookups_own_threads(loop)
    spec = activity_pools.PoolSpec(threads=threads, admission_cap=None)
    interceptor = activity_pools.install(
        loop, specs={"sends": spec}, default_max_workers=threads
    )
    pool = interceptor.pools["sends"]
    for _ in range(threads):
        loop.run_in_executor(None, release.wait)

    async def activity(body):
        activity_pools._current_route.set(activity_pools._Route(pool))
        await body()

    return activity, []


def _standalone_activity(loop, threads, release):
    """The standalone install's worker: one pool per queue."""
    loop.set_default_executor(embedded._QueueRoutingExecutor(max_workers=4))
    lookup_threads.give_lookups_own_threads(loop)
    queue_pool = ThreadPoolExecutor(max_workers=threads)
    interceptor = embedded._activity_interceptor(queue_pool)

    async def activity(body):
        class _Next:
            async def execute_activity(self, input):
                await body()

        await interceptor.intercept_activity(_Next()).execute_activity(object())

    return activity, [queue_pool]


def _run_worker_activity(loop, threads, release):
    """tfc.temporal.common.worker.run_worker: one pool for everything."""
    loop.set_default_executor(ThreadPoolExecutor(max_workers=threads))
    lookup_threads.give_lookups_own_threads(loop)

    async def activity(body):
        await body()

    return activity, []


def _send_from_every_thread(backend, setup, threads):
    """One send from each job thread at once.

    Returns whether they finished, the seconds taken, the updates dropped, and
    the names of the threads that looked Redis up.
    """
    layers = {
        "default": {
            "BACKEND": backend,
            "CONFIG": {"hosts": [settings.REDIS_URL], "prefix": "fi-test-send"},
        }
    }
    redis_host = urlsplit(settings.REDIS_URL).hostname
    resolve = socket.getaddrinfo
    looked_up_on = []
    all_busy = threading.Barrier(threads)
    release = threading.Event()
    to_shut_down = []

    def recording_resolve(host, *args, **kwargs):
        if host == redis_host:
            looked_up_on.append(threading.current_thread().name)
        return resolve(host, *args, **kwargs)

    def job():
        all_busy.wait(5)
        websocket_notifications.notify_environment_update(
            organization_id="org",
            workspace_id="workspace",
            resource=websocket_notifications.EnvironmentUpdateResource.SIMULATION_RUN,
        )

    async def every_job():
        activity, pools = setup(asyncio.get_running_loop(), threads, release)
        to_shut_down.extend(pools)
        body = sync_to_async(job, thread_sensitive=False)
        await asyncio.gather(*(activity(body) for _ in range(threads)))

    def cancel_all():
        for task in asyncio.all_tasks():
            task.cancel()

    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    try:
        with (
            override_settings(CHANNEL_LAYERS=layers),
            patch.object(websocket_notifications, "logger") as logger,
            patch.object(socket, "getaddrinfo", recording_resolve),
        ):
            # With no layer the send returns early and the test proves nothing.
            assert get_channel_layer() is not None
            started = time.monotonic()
            running = asyncio.run_coroutine_threadsafe(every_job(), loop)
            try:
                running.result(WAIT_SECONDS)
                finished = True
            except TimeoutError:
                finished = False
                # Frees the stuck threads, or the test process could not exit.
                loop.call_soon_threadsafe(cancel_all)
                time.sleep(1)
            seconds = time.monotonic() - started
    finally:
        release.set()
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        if not runner.is_alive():
            loop.close()
        for pool in to_shut_down:
            pool.shutdown(wait=False)
    return finished, seconds, logger.exception.call_count, looked_up_on


@pytest.mark.parametrize(
    "backend",
    [
        "channels_redis.core.RedisChannelLayer",
        "tfc.channel_layers.TimeLimitedRedisChannelLayer",
    ],
)
@pytest.mark.parametrize(
    ("setup", "threads"),
    [
        pytest.param(_unlisted_activity, 3, id="unlisted"),
        pytest.param(_listed_activity, 3, id="listed_shared_busy"),
        pytest.param(_standalone_activity, 3, id="standalone"),
        pytest.param(_standalone_activity, 1, id="standalone_one_slot"),
        pytest.param(_run_worker_activity, 3, id="run_worker"),
        pytest.param(_run_worker_activity, 1, id="run_worker_one_slot"),
    ],
)
def test_sends_from_a_full_pool_all_go_out(backend, setup, threads):
    # An address by name is looked up on a thread; a numeric one is not.
    with pytest.raises(ValueError):
        ipaddress.ip_address(urlsplit(settings.REDIS_URL).hostname)

    finished, seconds, dropped, looked_up_on = _send_from_every_thread(
        backend, setup, threads
    )

    print(
        f"RESULT {backend.rsplit('.', 1)[1]} {setup.__name__} threads={threads}: "
        f"finished={finished} seconds={seconds:.1f} dropped={dropped}"
    )
    assert finished, f"the job threads were still stuck after {seconds:.0f}s"
    assert dropped == 0, f"{dropped} of {threads} updates were lost"
    assert looked_up_on and all(
        name.startswith(lookup_threads.THREAD_NAME_PREFIX) for name in looked_up_on
    ), looked_up_on
