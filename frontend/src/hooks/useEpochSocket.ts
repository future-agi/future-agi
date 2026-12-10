import { useEffect, useRef, useState } from "react";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { openAuthenticatedSocket } from "src/components/websocket/open-authenticated-socket";
import { getCurrentAccessToken } from "src/components/websocket/socket-auth";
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
  affected_fix_run_ids: string[];
}

export interface IssueEpochUpdateData {
  job_id: string;
  environment_id: string;
  workspace_id: string | null;
  fix_run_id: string | null;
}

export type EpochSocketEvent =
  | { type: "epoch_update"; data: EpochUpdateData }
  | { type: "epoch_queue_changed"; data: EpochQueueChangedData }
  | { type: "issue_epoch_update"; data: IssueEpochUpdateData }
  | { type: "reconnected" };

export interface UseEpochSocketOptions {
  enabled?: boolean;
  workspaceId?: string | null;
  onEvent?: (event: EpochSocketEvent) => void;
}

export interface UseEpochSocketResult {
  connected: boolean;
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
  token: string;
  orgId: string;
  workspaceId: string;
  socket: WebSocket | null;
  connected: boolean;
  wasDisconnected: boolean;
  retries: number;
  reconnectTimer: ReturnType<typeof setTimeout> | null;
  pingTimer: ReturnType<typeof setInterval> | null;
  subscribers: Set<Subscriber>;
}

const EPOCH_EVENT_TYPES = new Set([
  "epoch_update",
  "epoch_queue_changed",
  "issue_epoch_update",
]);
const NO_RECONNECT_CODES = new Set<number>([
  WS_CLOSE_CODES.UNAUTHENTICATED,
  4002,
  WS_CLOSE_CODES.PERMISSION_DENIED,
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
  if (entry.pingTimer !== null) {
    clearInterval(entry.pingTimer);
    entry.pingTimer = null;
  }
}

function notifyConnected(entry: ConnectionEntry, connected: boolean): void {
  entry.connected = connected;
  entry.subscribers.forEach((sub) => {
    sub.onConnectedChange(connected);
  });
}

function openEntrySocket(entry: ConnectionEntry): void {
  if (entry.subscribers.size === 0) return;
  if (
    entry.socket &&
    (entry.socket.readyState === WebSocket.CONNECTING ||
      entry.socket.readyState === WebSocket.OPEN)
  ) {
    return;
  }

  const query: Record<string, string> = { scope: "epochs" };
  if (entry.workspaceId) query.workspace_id = entry.workspaceId;
  if (entry.orgId) query.organization_id = entry.orgId;

  const ws = openAuthenticatedSocket(
    "/ws/simulation-updates/",
    entry.token,
    query,
  );
  entry.socket = ws;

  ws.onopen = () => {
    if (entry.socket !== ws) return;
    entry.retries = 0;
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
    if (
      !parsed ||
      typeof parsed !== "object" ||
      !EPOCH_EVENT_TYPES.has((parsed as { type?: string }).type || "")
    ) {
      return;
    }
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
    notifyConnected(entry, false);

    if (entry.subscribers.size === 0) return;
    if (NO_RECONNECT_CODES.has(event.code)) {
      logger.warn("Epoch WebSocket auth/policy error:", event.code);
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
  onEvent,
}: UseEpochSocketOptions = {}): UseEpochSocketResult {
  const { user } = useSafeAuthContext();
  const authUser = user as AuthUserLike;
  const token = getCurrentAccessToken(authUser?.accessToken) || "";
  const orgId = authUser?.organization?.id
    ? String(authUser.organization.id)
    : safeSessionGet(SS_KEY_ORG_ID);
  const resolvedWorkspaceId =
    workspaceId !== undefined
      ? workspaceId || ""
      : safeSessionGet(SS_KEY_WORKSPACE_ID);

  const onEventRef = useRef(onEvent);
  onEventRef.current = onEvent;

  const [connected, setConnected] = useState(false);

  useEffect(() => {
    if (!enabled || !token) {
      setConnected(false);
      return undefined;
    }

    const key = `${token}|${orgId}|${resolvedWorkspaceId}`;
    let entry = connections.get(key);
    if (!entry) {
      entry = {
        key,
        token,
        orgId,
        workspaceId: resolvedWorkspaceId,
        socket: null,
        connected: false,
        wasDisconnected: false,
        retries: 0,
        reconnectTimer: null,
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
  }, [enabled, token, orgId, resolvedWorkspaceId]);

  return { connected };
}
