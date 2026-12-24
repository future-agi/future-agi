import { useEffect, useRef, useState } from "react";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { openAuthenticatedSocket } from "src/components/websocket/open-authenticated-socket";
import {
  AUTH_REJECTED_CLOSE_CODE,
  MAX_AUTH_FAILURES,
  getCurrentAccessToken,
  notifyAccountSwitchedClose,
  refreshRejectedSocketToken,
} from "src/components/websocket/socket-auth";
import { WS_CLOSE_CODES } from "src/utils/constants";
import logger from "src/utils/logger";
import { SS_KEY_ORG_ID, SS_KEY_WORKSPACE_ID } from "src/utils/sessionKeys";

export interface EpochUpdateData {
  event:
    | "created"
    | "state_changed"
    | "stage_changed"
    | "eval_grading_updated"
    | "disposition_changed";
  fix_run_id: string;
  environment_id: string;
  workspace_id: string | null;
  state: string;
  stage: string;
  step: string;
  queue?: Record<string, unknown> | null;
  eval_grading?: string | null;
}

export interface EpochQueueChangedData {
  workspace_id?: string | null;
  affected_fix_run_ids: string[];
}

export interface IssueEpochUpdateData {
  job_id: string;
  environment_id: string;
  workspace_id: string | null;
  fix_run_id: string | null;
}

export const ENVIRONMENT_UPDATE_RESOURCE = {
  HARNESS_JOB: "harness_job",
  CONVERSATION: "conversation",
  SIMULATION_RUN: "simulation_run",
  SOURCE_REVIEW: "source_review",
  SOURCE_GENERATION: "source_generation",
  VERSIONING: "versioning",
  EVIDENCE_IMPORT: "evidence_import",
  BENCHMARK_IMPORT: "benchmark_import",
  RELEASE_FIT: "release_fit",
  RUN_ASK: "run_ask",
  DEBUG_ANALYSIS: "debug_analysis",
} as const;

export type EnvironmentUpdateResource =
  (typeof ENVIRONMENT_UPDATE_RESOURCE)[keyof typeof ENVIRONMENT_UPDATE_RESOURCE];

export interface EnvironmentUpdateData {
  resource: EnvironmentUpdateResource | string;
  organization_id: string;
  workspace_id: string | null;
  environment_id?: string;
  job_id?: string;
  run_test_id?: string;
  test_execution_id?: string;
  call_execution_id?: string;
  review_id?: string;
  import_id?: string;
  ask_id?: string;
  progress_id?: string;
  agent_definition_id?: string;
  agent_version_id?: string;
  state?: string;
  stage?: string;
}

export type EpochSocketEvent =
  | { type: "epoch_update"; data: EpochUpdateData }
  | { type: "epoch_queue_changed"; data: EpochQueueChangedData }
  | { type: "issue_epoch_update"; data: IssueEpochUpdateData }
  | { type: "environment_update"; data: EnvironmentUpdateData }
  | { type: "reconnected" };

export interface UseEpochSocketOptions {
  enabled?: boolean;
  workspaceId?: string | null;
  environmentId?: string | null;
  fixRunId?: string | null;
  onEvent?: (event: EpochSocketEvent) => void;
}

export interface UseEpochSocketResult {
  connected: boolean;
  workspaceConnected: boolean;
}

type AuthUserLike =
  | {
      accessToken?: string;
      organization?: { id?: string | number | null } | null;
    }
  | null
  | undefined;

interface Subscriber {
  onEventRef: { current: ((event: EpochSocketEvent) => void) | undefined };
  onConnectedChange: (connected: boolean) => void;
}

interface ConnectionEntry {
  key: string;
  fallbackToken: string;
  orgId: string;
  workspaceId: string;
  environmentId: string;
  fixRunId: string;
  socket: WebSocket | null;
  socketId: number;
  refreshingSocketId: number | null;
  connected: boolean;
  hasReceivedFrame: boolean;
  wasDisconnected: boolean;
  retries: number;
  authFailures: number;
  reconnectTimer: ReturnType<typeof setTimeout> | null;
  refreshTimerRef: { current: ReturnType<typeof setTimeout> | null };
  pingTimer: ReturnType<typeof setInterval> | null;
  subscribers: Set<Subscriber>;
}

const EPOCH_EVENT_TYPES = new Set([
  "epoch_update",
  "epoch_queue_changed",
  "issue_epoch_update",
  "environment_update",
]);
const NO_RECONNECT_CODES = new Set<number>([
  WS_CLOSE_CODES.UNAUTHENTICATED,
  4002,
  4401,
  4403,
  4404,
  1008,
]);
const PING_INTERVAL_MS = 30_000;
const MAX_BACKOFF_MS = 30_000;

const connections = new Map<string, ConnectionEntry>();

function safeSessionGet(key: string): string {
  try {
    return typeof sessionStorage !== "undefined"
      ? sessionStorage.getItem(key) || ""
      : "";
  } catch {
    return "";
  }
}

function clearEntryTimers(entry: ConnectionEntry): void {
  if (entry.reconnectTimer !== null) {
    clearTimeout(entry.reconnectTimer);
    entry.reconnectTimer = null;
  }
  if (entry.refreshTimerRef.current !== null) {
    clearTimeout(entry.refreshTimerRef.current);
    entry.refreshTimerRef.current = null;
  }
  if (entry.pingTimer !== null) {
    clearInterval(entry.pingTimer);
    entry.pingTimer = null;
  }
}

function isEntrySocketCurrent(
  entry: ConnectionEntry,
  socketId: number,
): boolean {
  return (
    connections.get(entry.key) === entry &&
    entry.subscribers.size > 0 &&
    entry.socketId === socketId
  );
}

function notifyConnected(entry: ConnectionEntry, connected: boolean): void {
  entry.connected = connected;
  entry.subscribers.forEach((sub) => {
    sub.onConnectedChange(connected);
  });
}

async function refreshTokenThenReconnect(
  entry: ConnectionEntry,
  rejectedToken: string,
  socketId: number,
): Promise<void> {
  if (entry.refreshingSocketId === socketId) return;
  entry.refreshingSocketId = socketId;
  let canRetry = false;
  try {
    canRetry = await refreshRejectedSocketToken(
      rejectedToken,
      entry.fallbackToken,
      () => isEntrySocketCurrent(entry, socketId),
      entry.refreshTimerRef,
    );
  } finally {
    if (entry.refreshingSocketId === socketId) {
      entry.refreshingSocketId = null;
    }
  }
  if (!isEntrySocketCurrent(entry, socketId) || entry.socket) return;
  if (!canRetry) {
    entry.authFailures = MAX_AUTH_FAILURES;
    logger.warn("Epoch WebSocket auth rejected; stopping reconnect");
    return;
  }
  const delay = Math.min(
    1000 * 2 ** Math.max(0, entry.authFailures - 1),
    MAX_BACKOFF_MS,
  );
  entry.reconnectTimer = setTimeout(() => {
    entry.reconnectTimer = null;
    openEntrySocket(entry);
  }, delay);
}

function openEntrySocket(entry: ConnectionEntry): void {
  if (entry.subscribers.size === 0) return;
  if (entry.authFailures >= MAX_AUTH_FAILURES) return;
  if (entry.refreshingSocketId !== null) return;
  if (
    entry.socket &&
    (entry.socket.readyState === WebSocket.CONNECTING ||
      entry.socket.readyState === WebSocket.OPEN)
  ) {
    return;
  }

  const sentToken = getCurrentAccessToken(entry.fallbackToken);
  if (!sentToken) return;

  const query: Record<string, string> = { scope: "epochs" };
  if (entry.workspaceId) query.workspace_id = entry.workspaceId;
  if (entry.orgId) query.organization_id = entry.orgId;
  if (entry.environmentId) query.environment_id = entry.environmentId;
  if (entry.fixRunId) query.fix_run_id = entry.fixRunId;

  const ws = openAuthenticatedSocket(
    "/ws/simulation-updates/",
    sentToken,
    query,
  );
  entry.socketId += 1;
  const socketId = entry.socketId;
  entry.socket = ws;

  ws.onopen = () => {
    if (entry.socket !== ws) return;
    if (entry.pingTimer !== null) clearInterval(entry.pingTimer);
    entry.pingTimer = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          // Ignore send errors; onclose handles reconnect.
        }
      }
    }, PING_INTERVAL_MS);

    notifyConnected(entry, true);
    if (entry.wasDisconnected) {
      entry.wasDisconnected = false;
      [...entry.subscribers].forEach((sub) => {
        sub.onEventRef.current?.({ type: "reconnected" });
      });
    }
  };

  ws.onmessage = (event: MessageEvent) => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(String(event.data));
    } catch {
      return;
    }
    if (!parsed || typeof parsed !== "object") return;
    const frame = parsed as { type?: string; upgrade_required?: boolean };
    if (frame.upgrade_required === true) return;
    // Any non-upgrade frame (including pong) proves the token was accepted.
    entry.retries = 0;
    entry.authFailures = 0;
    entry.hasReceivedFrame = true;
    if (!EPOCH_EVENT_TYPES.has(frame.type || "")) return;
    const typed = parsed as EpochSocketEvent;
    [...entry.subscribers].forEach((sub) => {
      sub.onEventRef.current?.(typed);
    });
  };

  ws.onerror = () => {
    logger.warn("Epoch WebSocket error");
  };

  ws.onclose = (event: CloseEvent) => {
    if (entry.socket !== ws) return;
    entry.socket = null;
    if (entry.pingTimer !== null) {
      clearInterval(entry.pingTimer);
      entry.pingTimer = null;
    }
    const wasConnected = entry.connected;
    notifyConnected(entry, false);

    if (entry.subscribers.size === 0) return;
    if (NO_RECONNECT_CODES.has(event.code)) {
      notifyAccountSwitchedClose(event);
      logger.warn("Epoch WebSocket auth/policy error:", event.code);
      return;
    }
    if (event.code === AUTH_REJECTED_CLOSE_CODE) {
      if (wasConnected && entry.hasReceivedFrame) {
        entry.wasDisconnected = true;
      }
      entry.authFailures += 1;
      if (entry.authFailures >= MAX_AUTH_FAILURES) {
        logger.warn("Epoch WebSocket auth rejected max times");
        return;
      }
      void refreshTokenThenReconnect(entry, sentToken, socketId);
      return;
    }

    entry.wasDisconnected = true;
    const delay = Math.min(1000 * 2 ** entry.retries, MAX_BACKOFF_MS);
    entry.retries += 1;
    entry.reconnectTimer = setTimeout(() => {
      entry.reconnectTimer = null;
      openEntrySocket(entry);
    }, delay);
  };
}

function teardownEntry(entry: ConnectionEntry): void {
  clearEntryTimers(entry);
  const ws = entry.socket;
  entry.socket = null;
  entry.connected = false;
  if (ws) {
    try {
      ws.close();
    } catch {
      // Ignore close errors during teardown.
    }
  }
  connections.delete(entry.key);
}

/** Reset module-level Epoch WebSocket connections (for HMR and unit tests). */
export function __resetEpochSocketForTests(): void {
  [...connections.values()].forEach((entry) => {
    teardownEntry(entry);
  });
}

if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    __resetEpochSocketForTests();
  });
}

/** Track whether the browser tab is currently visible so idle list sockets pause in background tabs. */
export function usePageVisible(): boolean {
  const [visible, setVisible] = useState(() =>
    typeof document === "undefined"
      ? true
      : document.visibilityState !== "hidden",
  );
  useEffect(() => {
    if (typeof document === "undefined") return undefined;
    const onChange = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
  return visible;
}

/**
 * Subscribe to committed Epoch updates over the shared tab-level
 * ``ws/simulation-updates/?scope=epochs`` WebSocket.
 *
 * Multiple hooks mounted on the same page share one ref-counted WebSocket
 * connection and expose ``connected`` so polling intervals can dial back
 * while live push updates are active.
 */
export function useEpochSocket({
  enabled = true,
  workspaceId,
  environmentId,
  fixRunId,
  onEvent,
}: UseEpochSocketOptions = {}): UseEpochSocketResult {
  const { user } = useSafeAuthContext();
  const authUser = user as AuthUserLike;
  const authContextToken = authUser?.accessToken || "";
  const token = getCurrentAccessToken(authContextToken) || "";
  const fallbackToken = authContextToken || token;
  const orgId = authUser?.organization?.id
    ? String(authUser.organization.id)
    : safeSessionGet(SS_KEY_ORG_ID);
  const resolvedWorkspaceId =
    workspaceId !== undefined
      ? workspaceId || ""
      : safeSessionGet(SS_KEY_WORKSPACE_ID);
  const resolvedEnvironmentId = environmentId ? String(environmentId) : "";
  const resolvedFixRunId = fixRunId ? String(fixRunId) : "";

  const onEventRef = useRef(onEvent);
  onEventRef.current = onEvent;

  const [connected, setConnected] = useState(false);

  useEffect(() => {
    if (!enabled || !fallbackToken) {
      setConnected(false);
      return undefined;
    }

    const key = `${fallbackToken}|${orgId}|${resolvedWorkspaceId}|${resolvedEnvironmentId}|${resolvedFixRunId}`;
    let entry = connections.get(key);
    if (!entry) {
      entry = {
        key,
        fallbackToken,
        orgId,
        workspaceId: resolvedWorkspaceId,
        environmentId: resolvedEnvironmentId,
        fixRunId: resolvedFixRunId,
        socket: null,
        socketId: 0,
        refreshingSocketId: null,
        connected: false,
        hasReceivedFrame: false,
        wasDisconnected: false,
        retries: 0,
        authFailures: 0,
        reconnectTimer: null,
        refreshTimerRef: { current: null },
        pingTimer: null,
        subscribers: new Set(),
      };
      connections.set(key, entry);
    }

    const subscriber: Subscriber = {
      onEventRef,
      onConnectedChange: (nextConnected: boolean) =>
        setConnected(nextConnected),
    };
    entry.subscribers.add(subscriber);
    setConnected(entry.connected);
    openEntrySocket(entry);

    return () => {
      const current = connections.get(key);
      if (!current) return;
      current.subscribers.delete(subscriber);
      if (current.subscribers.size === 0) {
        teardownEntry(current);
      }
      setConnected(false);
    };
  }, [
    enabled,
    fallbackToken,
    orgId,
    resolvedWorkspaceId,
    resolvedEnvironmentId,
    resolvedFixRunId,
  ]);

  return {
    connected,
    workspaceConnected: connected && Boolean(resolvedWorkspaceId),
  };
}
