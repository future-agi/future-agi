import { useRef, useState, useSyncExternalStore } from "react";

import type { LiveRunSummaryApi } from "src/generated/api-contracts/api.schemas";
import {
  computeElapsedSeconds,
  computeEstimatedServerNowMs,
  computePauseCountdownSeconds,
  computeStalledState,
  parseIsoMs,
} from "./liveRunTiming";
import { LIVE_CLOCK_TICK_INTERVAL_MS } from "./liveRunView.constants";

/** What the live run page shows that changes with time alone. */
export interface LiveRunTimes {
  elapsedSeconds: number;
  isStalled: boolean;
  stalledSeconds: number;
  pauseRetrySeconds: number | null;
}

export interface LiveRunClock {
  read: () => LiveRunTimes;
  subscribe: (onTick: () => void) => () => void;
}

/** The browser's time as of the last tick; it ticks only while something listens. */
function createSecondTicker() {
  let now = Date.now();
  let timer: ReturnType<typeof setInterval> | undefined;
  const listeners = new Set<() => void>();
  return {
    get: () => now,
    subscribe: (onTick: () => void) => {
      listeners.add(onTick);
      if (!timer) {
        // Nothing listened until now, so the last tick may be long past.
        now = Date.now();
        timer = setInterval(() => {
          now = Date.now();
          listeners.forEach((listener) => listener());
        }, LIVE_CLOCK_TICK_INTERVAL_MS);
      }
      return () => {
        listeners.delete(onTick);
        if (listeners.size) return;
        clearInterval(timer);
        timer = undefined;
      };
    },
  };
}

const neverTicks = () => () => {};

/**
 * The run's clock, held outside React so a tick renders only what shows a
 * time. Read it with `useLiveRunTime`. Times count on from the server's own
 * clock, so a browser with the wrong time still shows the right ones.
 */
export function useLiveRunClock({
  run,
  serverNow,
  isTerminal,
}: {
  run: LiveRunSummaryApi | null;
  serverNow: string | null;
  isTerminal: boolean;
}): LiveRunClock {
  const [ticker] = useState(createSecondTicker);

  // When this browser first saw the server's latest time.
  const anchor = useRef<{
    serverNow: string | null;
    serverMs: number | null;
    clientMs: number | null;
  }>({ serverNow: null, serverMs: null, clientMs: null });
  const serverMs = parseIsoMs(serverNow);
  if (serverNow !== anchor.current.serverNow && serverMs != null) {
    anchor.current = { serverNow, serverMs, clientMs: Date.now() };
  }

  // When it first saw this pause, for one that doesn't say when it began.
  const pause = run?.pause;
  const pauseKey = pause
    ? `${pause.provider}:${pause.status_code}:${pause.retry_after_s}:${pause.since ?? ""}`
    : null;
  const pauseSeen = useRef<{ key: string | null; clientMs: number | null }>({
    key: null,
    clientMs: null,
  });
  if (pauseKey !== pauseSeen.current.key) {
    pauseSeen.current = {
      key: pauseKey,
      clientMs: pauseKey ? Date.now() : null,
    };
  }

  const read = () => {
    const anchorClientMs = anchor.current.clientMs;
    const clientNowMs = Math.max(ticker.get(), anchorClientMs ?? 0);
    const estimatedServerNowMs = computeEstimatedServerNowMs({
      serverNow,
      anchorServerMs: anchor.current.serverMs,
      anchorClientMs,
      clientNowMs,
    });
    const stalled = computeStalledState({
      status: run?.status,
      lastEventAt: run?.last_event_at,
      estimatedServerNowMs,
    });
    const pauseSeenMs = pauseSeen.current.clientMs;
    return {
      elapsedSeconds: computeElapsedSeconds({
        startedAt: run?.started_at,
        endedAt: run?.ended_at,
        estimatedServerNowMs,
      }),
      isStalled: stalled.isStalled,
      // Zero until it shows, so a run that isn't stalled doesn't count up unseen.
      stalledSeconds: stalled.isStalled ? stalled.silenceSeconds : 0,
      pauseRetrySeconds: computePauseCountdownSeconds({
        pause,
        estimatedServerNowMs,
        fallbackElapsedSeconds:
          pauseSeenMs == null ? 0 : (clientNowMs - pauseSeenMs) / 1000,
      }),
    };
  };

  return {
    read,
    subscribe: run && !isTerminal ? ticker.subscribe : neverTicks,
  };
}

/** One of the clock's times; renders again only when that one changes. */
export function useLiveRunTime<Name extends keyof LiveRunTimes>(
  clock: LiveRunClock,
  name: Name,
): LiveRunTimes[Name] {
  return useSyncExternalStore(clock.subscribe, () => clock.read()[name]);
}
