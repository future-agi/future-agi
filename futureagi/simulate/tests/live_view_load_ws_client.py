"""Standalone async WebSocket subscriber fleet process for LV-Q4 load tests.

Runs real TCP aiohttp WebSocket subscribers in isolated OS processes so client
JSON frame decoding across 200 concurrent subscribers never starves the HTTP
producer or snapshot latency timer in the main pytest process.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp


def _is_strictly_increasing(values: list[int]) -> bool:
    return all(left < right for left, right in zip(values, values[1:], strict=False))


@dataclass
class _FleetSubscriber:
    ws: aiohttp.ClientWebSocketResponse | None
    applied_seqs: list[int] = field(default_factory=list)
    last_applied_seq: int = 0
    disconnect_at_seq: int = 0
    buffering_ws_for_catchup: bool = False
    pending_ws_buffer: list[int] = field(default_factory=list)
    raw_rest_catchup_seqs: list[int] = field(default_factory=list)
    raw_rest_strictly_increasing: bool = False
    overlapping_ws_buffered_count: int = 0
    drain_task: asyncio.Task[None] | None = None


_FRAME_SEQ_CACHE_MAX = 1024


def _decode_event_seq(raw_text: str, cache: dict[str, int | None]) -> int | None:
    if raw_text in cache:
        return cache[raw_text]
    payload = json.loads(raw_text)
    seq_val: int | None = None
    if payload.get("type") == "event":
        raw_seq = payload.get("seq")
        if isinstance(raw_seq, int) and not isinstance(raw_seq, bool):
            seq_val = raw_seq
    if len(cache) >= _FRAME_SEQ_CACHE_MAX:
        cache.clear()
    cache[raw_text] = seq_val
    return seq_val


def _start_drain_task(
    subscriber: _FleetSubscriber,
    frame_seq_cache: dict[str, int | None],
) -> asyncio.Task[None]:
    async def _drain() -> None:
        ws = subscriber.ws
        if ws is None:
            return
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    if message.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        break
                    continue
                seq = _decode_event_seq(message.data, frame_seq_cache)
                if seq is None:
                    continue
                if subscriber.buffering_ws_for_catchup:
                    subscriber.pending_ws_buffer.append(seq)
                elif seq > subscriber.last_applied_seq:
                    subscriber.applied_seqs.append(seq)
                    subscriber.last_applied_seq = seq
        except (asyncio.CancelledError, aiohttp.ClientError):
            return

    return asyncio.create_task(_drain())


async def _close_subscribers(subscribers: list[_FleetSubscriber]) -> None:
    tasks: list[asyncio.Task[None]] = []
    for subscriber in subscribers:
        if subscriber.drain_task is not None and not subscriber.drain_task.done():
            subscriber.drain_task.cancel()
            tasks.append(subscriber.drain_task)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    close_coros = []
    for subscriber in subscribers:
        if subscriber.ws is not None and not subscriber.ws.closed:
            close_coros.append(subscriber.ws.close())
        subscriber.ws = None
        subscriber.drain_task = None
    if close_coros:
        await asyncio.gather(*close_coros, return_exceptions=True)


async def _fetch_rest_events_after(
    session: aiohttp.ClientSession,
    *,
    events_url: str,
    headers: dict[str, str],
    after_seq: int,
    page_limit: int,
) -> list[int]:
    cursor = str(after_seq) if after_seq > 0 else ""
    collected_seqs: list[int] = []
    while True:
        params: dict[str, Any] = {"limit": page_limit}
        if cursor:
            params["after"] = cursor
        async with session.get(
            events_url,
            params=params,
            headers={**headers, "Connection": "close"},
        ) as response:
            body = await response.json()
            if response.status != 200:
                raise RuntimeError(
                    f"REST catch-up returned HTTP {response.status}: {body}"
                )
        collected_seqs.extend(item["seq"] for item in body["events"])
        if not body["has_more"]:
            break
        if body["cursor"] == cursor:
            raise RuntimeError("REST catch-up cursor stalled while has_more=True")
        cursor = body["cursor"]
    return collected_seqs


async def _reconnect_one_subscriber(
    session: aiohttp.ClientSession,
    *,
    index: int,
    subscriber: _FleetSubscriber,
    ws_url: str,
    ws_protocols: tuple[str, ...],
    events_url: str,
    headers: dict[str, str],
    page_limit: int,
    stagger_seconds: float,
    frame_seq_cache: dict[str, int | None],
) -> list[int]:
    if stagger_seconds > 0.0 and index > 0:
        await asyncio.sleep(index * stagger_seconds)
    ws = await session.ws_connect(ws_url, protocols=ws_protocols, heartbeat=30.0)
    subscriber.ws = ws
    subscriber.drain_task = _start_drain_task(subscriber, frame_seq_cache)
    return await _fetch_rest_events_after(
        session,
        events_url=events_url,
        headers=headers,
        after_seq=subscriber.disconnect_at_seq,
        page_limit=page_limit,
    )


def _write_reply(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


async def _run_fleet_loop() -> None:
    loop = asyncio.get_running_loop()
    connector = aiohttp.TCPConnector(limit=0, limit_per_host=0)
    timeout = aiohttp.ClientTimeout(total=60)
    steady_subscribers: list[_FleetSubscriber] = []
    reconnecting_subscribers: list[_FleetSubscriber] = []
    ws_url = ""
    ws_protocols: tuple[str, ...] = ()
    events_url = ""
    headers: dict[str, str] = {}
    page_limit = 500
    frame_seq_cache: dict[str, int | None] = {}

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        try:
            while True:
                raw_line = await loop.run_in_executor(None, sys.stdin.readline)
                if not raw_line:
                    break
                command = json.loads(raw_line)
                cmd = command["cmd"]

                if cmd == "connect":
                    ws_url = str(command["ws_url"])
                    ws_protocols = tuple(
                        str(p) for p in command.get("ws_protocols", ())
                    )
                    events_url = str(command["events_url"])
                    headers = dict(command["headers"])
                    page_limit = int(command.get("events_page_limit", 500))
                    steady_count = int(command["steady_count"])
                    reconnecting_count = int(command["reconnecting_count"])
                    total = steady_count + reconnecting_count
                    sockets: list[aiohttp.ClientWebSocketResponse] = []
                    for offset in range(0, total, 25):
                        wave_size = min(25, total - offset)
                        wave = await asyncio.gather(
                            *(
                                session.ws_connect(
                                    ws_url, protocols=ws_protocols, heartbeat=30.0
                                )
                                for _ in range(wave_size)
                            )
                        )
                        sockets.extend(wave)
                    all_subs = [_FleetSubscriber(ws=ws) for ws in sockets]
                    for subscriber in all_subs:
                        subscriber.drain_task = _start_drain_task(
                            subscriber, frame_seq_cache
                        )
                    steady_subscribers = all_subs[:steady_count]
                    reconnecting_subscribers = all_subs[steady_count:]
                    _write_reply({"ok": True, "connected": len(all_subs)})

                elif cmd == "wait_warmup":
                    min_seq = int(command.get("min_seq", 1))
                    wait_timeout = float(command.get("timeout", 30.0))
                    all_subs = [*steady_subscribers, *reconnecting_subscribers]
                    deadline = time.perf_counter() + wait_timeout
                    while time.perf_counter() < deadline and any(
                        sub.last_applied_seq < min_seq for sub in all_subs
                    ):
                        await asyncio.sleep(0.01)
                    _write_reply(
                        {
                            "ok": True,
                            "min_seq": min(
                                (sub.last_applied_seq for sub in all_subs), default=0
                            ),
                        }
                    )

                elif cmd == "status":
                    min_steady = min(
                        (sub.last_applied_seq for sub in steady_subscribers), default=0
                    )
                    _write_reply({"ok": True, "min_steady_seq": min_steady})

                elif cmd == "disconnect_reconnecting":
                    await _close_subscribers(reconnecting_subscribers)
                    for subscriber in reconnecting_subscribers:
                        subscriber.disconnect_at_seq = subscriber.last_applied_seq
                        subscriber.pending_ws_buffer = []
                        subscriber.buffering_ws_for_catchup = True
                    _write_reply(
                        {
                            "ok": True,
                            "disconnected": len(reconnecting_subscribers),
                        }
                    )

                elif cmd == "reconnect_and_catchup":
                    overlap_wait = float(command.get("overlap_wait_seconds", 1.5))
                    stagger_seconds = float(
                        command.get("reconnect_stagger_seconds", 0.05)
                    )

                    rest_results = list(
                        await asyncio.gather(
                            *(
                                _reconnect_one_subscriber(
                                    session,
                                    index=index,
                                    subscriber=subscriber,
                                    ws_url=ws_url,
                                    ws_protocols=ws_protocols,
                                    events_url=events_url,
                                    headers=headers,
                                    page_limit=page_limit,
                                    stagger_seconds=stagger_seconds,
                                    frame_seq_cache=frame_seq_cache,
                                )
                                for index, subscriber in enumerate(
                                    reconnecting_subscribers
                                )
                            )
                        )
                    )

                    overlap_deadline = time.perf_counter() + overlap_wait
                    while (
                        reconnecting_subscribers
                        and time.perf_counter() < overlap_deadline
                        and not any(
                            sub.pending_ws_buffer for sub in reconnecting_subscribers
                        )
                    ):
                        await asyncio.sleep(0.02)

                    raw_rest_valid = 0
                    overlapping_ws_frames = 0
                    for subscriber, raw_rest_seqs in zip(
                        reconnecting_subscribers, rest_results, strict=True
                    ):
                        subscriber.raw_rest_catchup_seqs = raw_rest_seqs
                        subscriber.raw_rest_strictly_increasing = (
                            bool(raw_rest_seqs)
                            and _is_strictly_increasing(raw_rest_seqs)
                            and raw_rest_seqs[0] == subscriber.disconnect_at_seq + 1
                        )
                        if subscriber.raw_rest_strictly_increasing:
                            raw_rest_valid += 1
                        for seq in raw_rest_seqs:
                            if seq > subscriber.last_applied_seq:
                                subscriber.applied_seqs.append(seq)
                                subscriber.last_applied_seq = seq
                        subscriber.overlapping_ws_buffered_count = len(
                            subscriber.pending_ws_buffer
                        )
                        overlapping_ws_frames += (
                            subscriber.overlapping_ws_buffered_count
                        )
                        for seq in subscriber.pending_ws_buffer:
                            if seq > subscriber.last_applied_seq:
                                subscriber.applied_seqs.append(seq)
                                subscriber.last_applied_seq = seq
                        subscriber.pending_ws_buffer.clear()
                        subscriber.buffering_ws_for_catchup = False

                    _write_reply(
                        {
                            "ok": True,
                            "raw_rest_valid": raw_rest_valid,
                            "overlapping_ws_frames": overlapping_ws_frames,
                        }
                    )

                elif cmd == "finish":
                    total_live_events = int(command["total_live_events"])
                    wait_timeout = float(command.get("timeout", 30.0))
                    all_subs = [*steady_subscribers, *reconnecting_subscribers]
                    deadline = time.perf_counter() + wait_timeout
                    while time.perf_counter() < deadline and any(
                        sub.last_applied_seq < total_live_events for sub in all_subs
                    ):
                        await asyncio.sleep(0.02)

                    expected_seqs = list(range(1, total_live_events + 1))
                    expected_set = set(expected_seqs)

                    steady_complete = 0
                    reconnected_complete = 0
                    lost_events_count = 0
                    out_of_order_count = 0

                    for subscriber in steady_subscribers:
                        if subscriber.applied_seqs == expected_seqs:
                            steady_complete += 1
                        lost_events_count += len(
                            expected_set - set(subscriber.applied_seqs)
                        )
                        if not _is_strictly_increasing(subscriber.applied_seqs):
                            out_of_order_count += 1

                    for subscriber in reconnecting_subscribers:
                        if subscriber.applied_seqs == expected_seqs:
                            reconnected_complete += 1
                        lost_events_count += len(
                            expected_set - set(subscriber.applied_seqs)
                        )
                        if (
                            not _is_strictly_increasing(subscriber.applied_seqs)
                            or not subscriber.raw_rest_strictly_increasing
                        ):
                            out_of_order_count += 1

                    min_missed = (
                        min(
                            len(sub.raw_rest_catchup_seqs)
                            for sub in reconnecting_subscribers
                        )
                        if reconnecting_subscribers
                        else 0
                    )
                    raw_rest_valid_count = sum(
                        1
                        for sub in reconnecting_subscribers
                        if sub.raw_rest_strictly_increasing
                    )
                    await _close_subscribers(all_subs)
                    _write_reply(
                        {
                            "ok": True,
                            "steady_complete": steady_complete,
                            "reconnected_complete": reconnected_complete,
                            "raw_rest_valid_count": raw_rest_valid_count,
                            "min_missed_during_disconnect": min_missed,
                            "lost_events_count": lost_events_count,
                            "out_of_order_count": out_of_order_count,
                            "overlapping_ws_frames": sum(
                                sub.overlapping_ws_buffered_count
                                for sub in reconnecting_subscribers
                            ),
                        }
                    )
                    break

                else:
                    raise ValueError(f"Unknown fleet command: {cmd}")
        finally:
            await _close_subscribers([*steady_subscribers, *reconnecting_subscribers])


def main() -> None:
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    asyncio.run(_run_fleet_loop())


if __name__ == "__main__":
    main()
