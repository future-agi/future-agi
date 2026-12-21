import { useCallback, useEffect, useRef } from "react";

import {
  ENVIRONMENT_UPDATE_RESOURCE,
  type EnvironmentUpdateData,
  type EpochSocketEvent,
  useEpochSocket,
  usePageVisible,
} from "src/hooks/useEpochSocket";

export { ENVIRONMENT_UPDATE_RESOURCE };
export type { EnvironmentUpdateData };

export const MIN_FALLBACK_POLL_MS = 5_000;
export const MAX_FALLBACK_POLL_MS = 30_000;
export const DEFAULT_ENVIRONMENT_EVENT_DEBOUNCE_MS = 250;
export const ENVIRONMENT_LIST_STALE_TIME_MS = 30_000;
export const ENVIRONMENTS_TABLE_STALE_TIME_MS = 60_000;

export type EnvironmentStatusEvent =
  | { type: "environment_update"; data: EnvironmentUpdateData }
  | { type: "reconnected" }
  | { type: "visible" };

export interface QueryLike {
  state?: {
    dataUpdateCount?: number;
    data?: unknown;
  };
}

export interface FallbackPollOptions {
  active: boolean;
  baseMs?: number;
  maxMs?: number;
  signature?: string;
}

export interface BackoffTracker {
  nextDelay: (
    query: QueryLike | undefined,
    options?: { baseMs?: number; maxMs?: number; signature?: string },
  ) => number;
  reset: () => void;
}

export function isDocumentHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

export function backedOffPollMs(
  baseMs: number,
  unchangedPolls = 0,
  maxMs = MAX_FALLBACK_POLL_MS,
): number {
  const floorMs = Math.max(baseMs, MIN_FALLBACK_POLL_MS);
  const ceilingMs = Math.max(maxMs, floorMs);
  const step = Math.max(0, unchangedPolls);
  return Math.min(floorMs * 2 ** step, ceilingMs);
}

function safeSignature(data: unknown): string {
  if (data === undefined) return "undefined";
  if (data === null) return "null";
  try {
    return JSON.stringify(data, (key, value) =>
      key === "requestedAt" ? undefined : value,
    );
  } catch {
    return String(data);
  }
}

export function createBackoffTracker(): BackoffTracker {
  let lastUpdateCount: number | null = null;
  let lastSignature: string | undefined;
  let unchangedPolls = 0;

  return {
    nextDelay(
      query: QueryLike | undefined,
      {
        baseMs = MIN_FALLBACK_POLL_MS,
        maxMs = MAX_FALLBACK_POLL_MS,
        signature,
      }: { baseMs?: number; maxMs?: number; signature?: string } = {},
    ): number {
      const updateCount = query?.state?.dataUpdateCount ?? 0;
      const resolvedSignature =
        signature !== undefined ? signature : safeSignature(query?.state?.data);
      if (lastUpdateCount === null) {
        lastUpdateCount = updateCount;
        lastSignature = resolvedSignature;
        unchangedPolls = 0;
      } else if (updateCount !== lastUpdateCount) {
        lastUpdateCount = updateCount;
        if (resolvedSignature === lastSignature) {
          unchangedPolls += 1;
        } else {
          lastSignature = resolvedSignature;
          unchangedPolls = 0;
        }
      }
      return backedOffPollMs(baseMs, unchangedPolls, maxMs);
    },
    reset(): void {
      lastUpdateCount = null;
      lastSignature = undefined;
      unchangedPolls = 0;
    },
  };
}

export interface UseEnvironmentStatusSocketOptions {
  enabled?: boolean;
  workspaceId?: string | null;
  matches?: (data: EnvironmentUpdateData) => boolean;
  onInvalidate?: (event: EnvironmentStatusEvent) => void;
  debounceMs?: number;
  refreshOnVisible?: boolean;
}

export interface UseEnvironmentStatusSocketResult {
  connected: boolean;
  pageVisible: boolean;
  fallbackRefetchInterval: (
    query: QueryLike | undefined,
    options: FallbackPollOptions,
  ) => number | false;
  resetBackoff: () => void;
}

/**
 * Subscribe to Environment status push events over the shared simulation
 * WebSocket (`useEpochSocket`), invalidating matching React Query caches and
 * providing a disconnected-only, visibility-aware, backed-off fallback poll.
 */
export function useEnvironmentStatusSocket({
  enabled = true,
  workspaceId,
  matches,
  onInvalidate,
  debounceMs = DEFAULT_ENVIRONMENT_EVENT_DEBOUNCE_MS,
  refreshOnVisible = true,
}: UseEnvironmentStatusSocketOptions = {}): UseEnvironmentStatusSocketResult {
  const pageVisible = usePageVisible();
  const matchesRef = useRef(matches);
  matchesRef.current = matches;
  const onInvalidateRef = useRef(onInvalidate);
  onInvalidateRef.current = onInvalidate;
  const debounceMsRef = useRef(debounceMs);
  debounceMsRef.current = debounceMs;
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const backoffRef = useRef<BackoffTracker>(createBackoffTracker());

  const clearDebounce = useCallback(() => {
    if (debounceTimerRef.current !== null) {
      clearTimeout(debounceTimerRef.current);
      debounceTimerRef.current = null;
    }
  }, []);

  useEffect(() => () => clearDebounce(), [clearDebounce]);

  const { workspaceConnected: connected } = useEpochSocket({
    enabled: Boolean(enabled && pageVisible),
    workspaceId,
    onEvent: (event: EpochSocketEvent) => {
      if (event.type === "reconnected") {
        clearDebounce();
        backoffRef.current.reset();
        onInvalidateRef.current?.({ type: "reconnected" });
        return;
      }
      if (event.type !== "environment_update") return;
      if (matchesRef.current && !matchesRef.current(event.data)) return;
      backoffRef.current.reset();
      const delay = debounceMsRef.current;
      if (delay <= 0) {
        clearDebounce();
        onInvalidateRef.current?.(event);
        return;
      }
      clearDebounce();
      debounceTimerRef.current = setTimeout(() => {
        debounceTimerRef.current = null;
        onInvalidateRef.current?.(event);
      }, delay);
    },
  });

  const wasHiddenRef = useRef(!pageVisible);
  useEffect(() => {
    const returnedToVisible = wasHiddenRef.current && pageVisible;
    wasHiddenRef.current = !pageVisible;
    if (returnedToVisible && enabled && refreshOnVisible) {
      backoffRef.current.reset();
      onInvalidateRef.current?.({ type: "visible" });
    }
  }, [pageVisible, enabled, refreshOnVisible]);

  const fallbackRefetchInterval = useCallback(
    (
      query: QueryLike | undefined,
      {
        active,
        baseMs = MIN_FALLBACK_POLL_MS,
        maxMs = MAX_FALLBACK_POLL_MS,
        signature,
      }: FallbackPollOptions,
    ): number | false => {
      if (!active) {
        backoffRef.current.reset();
        return false;
      }
      if (!pageVisible || isDocumentHidden()) {
        return false;
      }
      if (connected) {
        backoffRef.current.reset();
        return false;
      }
      return backoffRef.current.nextDelay(query, { baseMs, maxMs, signature });
    },
    [connected, pageVisible],
  );

  const resetBackoff = useCallback(() => {
    backoffRef.current.reset();
  }, []);

  return {
    connected,
    pageVisible,
    fallbackRefetchInterval,
    resetBackoff,
  };
}
