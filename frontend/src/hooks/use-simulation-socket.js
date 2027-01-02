import { useEffect, useRef, useCallback } from "react";
import { useAuthContext } from "src/auth/hooks";
import { requestWebSocketUrl } from "src/components/websocket/use-socket";
import {
  MAX_SOCKET_FAILURES,
  useSocketResume,
  useSocketSessionToken,
} from "src/components/websocket/socket-recovery";
import {
  AUTH_REJECTED_CLOSE_CODE,
  MAX_AUTH_FAILURES,
  getCurrentAccessToken,
  notifyAccountSwitchedClose,
  refreshRejectedSocketToken,
} from "src/components/websocket/socket-auth";
import logger from "src/utils/logger";

const RECONNECT_BASE_DELAY = 1000;
const MAX_RECONNECT_DELAY = 30000;
// A socket that stayed open this long before it closed was a working
// connection, so the next reconnect starts again from the base delay.
const STABLE_CONNECTION_MS = 10000;

// Exponential back-off, capped.
const backoffDelay = (attempt) =>
  Math.min(RECONNECT_BASE_DELAY * 2 ** attempt, MAX_RECONNECT_DELAY);

/**
 * Opens a dedicated WebSocket to `ws/simulation-updates/` for the given
 * testId and invokes `onUpdate` whenever a `simulation_update` message
 * arrives, and without data once a lost connection is back.  Auto-reconnects
 * on close with exponential back-off.
 *
 * The access token never travels in the socket URL: a single-use ticket is
 * minted over authenticated POST before opening the socket. After a 4003
 * rejection the hook refreshes the credential before reconnecting.
 *
 * Usage:
 *   useSimulationSocket(testId, () => refreshGrid());
 */
export const useSimulationSocket = (testId, onUpdate) => {
  const { user } = useAuthContext();
  const sessionToken = useSocketSessionToken(user?.accessToken);
  const socketRef = useRef(null);
  const onUpdateRef = useRef(onUpdate);
  onUpdateRef.current = onUpdate;
  const retriesRef = useRef(0);
  // The test whose open connection was lost: its updates since may be missed.
  const lostTestRef = useRef(null);
  const timerRef = useRef(null);
  // Track whether the hook is still mounted
  const mountedRef = useRef(true);
  const pendingRef = useRef(false);
  const connectRef = useRef(null);
  const contextTokenRef = useRef(null);
  // Whether the server rejected this tab's context token. The REST client
  // refreshes the token in storage only, so later attempts use the stored
  // token once a rejection occurs.
  const contextTokenRejectedRef = useRef(false);
  const authFailuresRef = useRef(0);
  // Every socket gets an id. A token refresh acts only for the socket whose
  // rejection started it, and only while no newer socket has been opened.
  const socketIdRef = useRef(0);
  const refreshingRef = useRef(null);

  const scheduleReconnect = useCallback((delay) => {
    if (!mountedRef.current) return;
    clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      connectRef.current?.();
    }, delay);
  }, []);

  // After the server rejects the token, get a current one before the next
  // attempt, then reconnect with the back-off for the rejection count.
  const refreshThenReconnect = useCallback(
    async (rejectedToken, socketId) => {
      if (refreshingRef.current === socketId) return;

      refreshingRef.current = socketId;
      let canRetry;
      try {
        canRetry = await refreshRejectedSocketToken(
          rejectedToken,
          contextTokenRef.current,
          () => mountedRef.current && socketIdRef.current === socketId,
          timerRef,
        );
      } finally {
        if (refreshingRef.current === socketId) refreshingRef.current = null;
      }

      // A newer socket was opened, or the hook switched tests or unmounted,
      // while the refresh ran; its result is ignored.
      if (socketIdRef.current !== socketId) return;

      if (!canRetry) {
        // There is nothing to refresh with. A new token, or a switch to
        // another test, restores the budget.
        authFailuresRef.current = MAX_AUTH_FAILURES;
        return;
      }

      if (!mountedRef.current || socketRef.current) return;
      scheduleReconnect(backoffDelay(authFailuresRef.current - 1));
    },
    [scheduleReconnect],
  );

  const connect = useCallback(async () => {
    const contextToken = sessionToken;
    if (!contextToken || !testId || !mountedRef.current || pendingRef.current) {
      return;
    }
    if (contextTokenRef.current !== contextToken) {
      // A new sign-in or silent refresh starts with a full budget.
      authFailuresRef.current = 0;
      retriesRef.current = 0;
      contextTokenRejectedRef.current = false;
      contextTokenRef.current = contextToken;
    }

    // The server kept rejecting the token or ticket issuance failed too many
    // times. A new token, or a switch to another test, restores the budget.
    if (
      authFailuresRef.current >= MAX_AUTH_FAILURES ||
      retriesRef.current >= MAX_SOCKET_FAILURES
    ) {
      return;
    }
    timerRef.current = null;

    // Don't open a second socket if one is already connecting/open
    if (
      socketRef.current &&
      (socketRef.current.readyState === WebSocket.CONNECTING ||
        socketRef.current.readyState === WebSocket.OPEN)
    ) {
      return;
    }

    const token = contextTokenRejectedRef.current
      ? getCurrentAccessToken(contextToken)
      : contextToken;
    socketIdRef.current += 1;
    const socketId = socketIdRef.current;
    pendingRef.current = true;
    let ws;
    try {
      const url = await requestWebSocketUrl(token, "/ws/simulation-updates/", {
        test_id: String(testId),
      });
      if (!mountedRef.current || socketIdRef.current !== socketId) return;
      ws = new WebSocket(url);
    } catch (error) {
      if (mountedRef.current && socketIdRef.current === socketId) {
        if (error?.retryable === false) {
          retriesRef.current = MAX_SOCKET_FAILURES;
          return;
        }
        scheduleReconnect(backoffDelay(retriesRef.current++));
      }
      return;
    } finally {
      if (socketIdRef.current === socketId) pendingRef.current = false;
    }
    socketRef.current = ws;
    let openedAt = null;

    ws.onopen = () => {
      // The server can accept the handshake and then close with a code, so
      // opening alone leaves the back-off as it is.
      openedAt = Date.now();
      // Updates sent while there was no connection are not sent again.
      const missed = lostTestRef.current === testId;
      lostTestRef.current = null;
      if (missed) onUpdateRef.current?.();
    };

    ws.onmessage = (event) => {
      // A server message shows the token was accepted.
      retriesRef.current = 0;
      authFailuresRef.current = 0;
      try {
        const parsed = JSON.parse(event.data);
        if (parsed?.type === "simulation_update") {
          onUpdateRef.current?.(parsed.data);
        }
      } catch {
        // ignore non-JSON
      }
    };

    ws.onerror = () => {
      logger.warn("Simulation WebSocket error");
    };

    ws.onclose = (event) => {
      // Only act if this is still the current socket. A replaced socket (for
      // example after a React StrictMode double-mount or a test switch) must
      // not clear the ref or schedule a reconnect.
      if (socketRef.current !== ws) return;
      socketRef.current = null;
      if (!mountedRef.current) return;
      if (openedAt !== null) lostTestRef.current = testId;

      // Auth-related errors: do NOT retry
      if ([4001, 4401, 4403, 1008].includes(event.code)) {
        notifyAccountSwitchedClose(event);
        logger.warn("WebSocket auth/policy error:", event.code);
        return;
      }

      // A connection that stayed open long enough was working.
      if (openedAt !== null && Date.now() - openedAt >= STABLE_CONNECTION_MS) {
        retriesRef.current = 0;
      }

      if (event.code === AUTH_REJECTED_CLOSE_CODE) {
        if (token === contextTokenRef.current) {
          contextTokenRejectedRef.current = true;
        }
        authFailuresRef.current += 1;
        if (authFailuresRef.current >= MAX_AUTH_FAILURES) {
          logger.warn("Simulation WebSocket token rejected; not reconnecting");
          return;
        }
        refreshThenReconnect(token, socketId);
        return;
      }

      scheduleReconnect(backoffDelay(retriesRef.current));
      retriesRef.current += 1;
    };
  }, [sessionToken, testId, scheduleReconnect, refreshThenReconnect]);

  useSocketResume(() => {
    if (
      socketRef.current?.readyState === WebSocket.OPEN ||
      pendingRef.current
    ) {
      return;
    }
    clearTimeout(timerRef.current);
    timerRef.current = null;
    retriesRef.current = 0;
    connect();
  });

  useEffect(() => {
    connectRef.current = connect;
    mountedRef.current = true;
    retriesRef.current = 0;
    connect();
    return () => {
      mountedRef.current = false;
      pendingRef.current = false;
      clearTimeout(timerRef.current);
      timerRef.current = null;
      // A refresh or ticket request still running belongs to the old socket; invalidate it.
      socketIdRef.current += 1;
      refreshingRef.current = null;
      retriesRef.current = 0;
      authFailuresRef.current = 0;
      if (socketRef.current) {
        socketRef.current.close();
        socketRef.current = null;
      }
    };
  }, [connect]);
};
