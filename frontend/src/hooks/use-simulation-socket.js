import { useEffect, useRef, useCallback } from "react";
import { useAuthContext } from "src/auth/hooks";
import { openAuthenticatedSocket } from "src/components/websocket/open-authenticated-socket";
import {
  AUTH_REJECTED_CLOSE_CODE,
  MAX_AUTH_FAILURES,
  getCurrentAccessToken,
  refreshRejectedSocketToken,
} from "src/components/websocket/socket-auth";
import logger from "src/utils/logger";

const RECONNECT_BASE_DELAY = 1000;
const MAX_RECONNECT_DELAY = 30000;

// An open socket that lasts this long resets the reconnect back-off.
const STABLE_OPEN_MS = 10000;

// Exponential backoff, capped. Token rejections back off on their own count:
// the server accepts the handshake before it checks the token, so "open"
// alone does not mean the token was accepted.
const backoffDelay = (attempt) =>
  Math.min(RECONNECT_BASE_DELAY * 2 ** attempt, MAX_RECONNECT_DELAY);

/**
 * Opens a dedicated WebSocket to `ws/simulation-updates/` for the given
 * testId and invokes `onUpdate` whenever a `simulation_update` message
 * arrives.  Auto-reconnects on close with exponential back-off.
 *
 * Usage:
 *   useSimulationSocket(testId, () => refreshGrid());
 */
export const useSimulationSocket = (testId, onUpdate) => {
  const { user } = useAuthContext();
  const socketRef = useRef(null);
  const onUpdateRef = useRef(onUpdate);
  onUpdateRef.current = onUpdate;
  const retriesRef = useRef(0);
  // When the current socket opened; a socket that stays open this long
  // counts as a good connection for the back-off.
  const openedAtRef = useRef(null);
  const timerRef = useRef(null);
  // Track whether the hook is still mounted
  const mountedRef = useRef(true);
  const connectRef = useRef(null);
  const contextTokenRef = useRef(null);
  const authFailuresRef = useRef(0);
  // Each socket gets an id; a token refresh only acts for the socket whose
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

  // After the server rejects a token, make sure the next attempt carries a
  // current one before reconnecting.
  const refreshTokenThenReconnect = useCallback(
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

      // A newer socket was opened while refreshing (for example after a
      // test switch); its own close decides whether to reconnect.
      if (socketIdRef.current !== socketId) return;

      if (!canRetry) {
        // Nothing to refresh with; a new sign-in brings a new token.
        authFailuresRef.current = MAX_AUTH_FAILURES;
        return;
      }

      // Unmounted, or the hook already reconnected while refreshing.
      if (!mountedRef.current || socketRef.current) return;
      scheduleReconnect(backoffDelay(authFailuresRef.current - 1));
    },
    [scheduleReconnect],
  );

  const connect = useCallback(() => {
    const contextToken = user?.accessToken;
    if (contextTokenRef.current !== contextToken) {
      // A new sign-in gets a fresh budget of token rejections.
      authFailuresRef.current = 0;
      contextTokenRef.current = contextToken;
    }
    // The REST client refreshes the stored token without updating the auth
    // context, so each attempt, including a reconnect, reads the current one.
    const token = getCurrentAccessToken(contextToken);
    if (!token || !testId) return;

    // The server keeps rejecting the token; only a new token reconnects.
    if (authFailuresRef.current >= MAX_AUTH_FAILURES) return;

    // Don't open a second socket if one is already connecting/open
    if (
      socketRef.current &&
      (socketRef.current.readyState === WebSocket.CONNECTING ||
        socketRef.current.readyState === WebSocket.OPEN)
    ) {
      return;
    }

    // The token travels in the subprotocol offer, never in the URL.
    const ws = openAuthenticatedSocket("/ws/simulation-updates/", token, {
      test_id: testId,
    });
    socketIdRef.current += 1;
    const socketId = socketIdRef.current;
    socketRef.current = ws;

    ws.onopen = () => {
      // The server can accept only to deliver a close code (1011 when it
      // cannot check the sign-in), so opening alone does not reset the
      // back-off. A server frame, or staying open STABLE_OPEN_MS, does.
      openedAtRef.current = Date.now();
    };

    ws.onmessage = (event) => {
      // A server frame means the token was accepted.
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
      // Only act if this is still the current socket — prevents stale
      // sockets (e.g. from React StrictMode double-mount) from wiping
      // the ref or triggering spurious reconnects.
      if (socketRef.current !== ws) return;
      socketRef.current = null;

      // Auth-related errors → do NOT retry
      if ([4001, 4401, 4403, 1008].includes(event.code)) {
        logger.warn("WebSocket auth/policy error:", event.code);
        return;
      }

      if (!mountedRef.current) return;

      if (event.code === AUTH_REJECTED_CLOSE_CODE) {
        authFailuresRef.current += 1;
        if (authFailuresRef.current >= MAX_AUTH_FAILURES) {
          logger.warn("Simulation WebSocket token rejected; not reconnecting");
          return;
        }
        refreshTokenThenReconnect(token, socketId);
        return;
      }

      if (
        openedAtRef.current !== null &&
        Date.now() - openedAtRef.current >= STABLE_OPEN_MS
      ) {
        retriesRef.current = 0;
      }
      openedAtRef.current = null;
      scheduleReconnect(backoffDelay(retriesRef.current));
      retriesRef.current += 1;
    };
  }, [user?.accessToken, testId, scheduleReconnect, refreshTokenThenReconnect]);

  useEffect(() => {
    connectRef.current = connect;
    mountedRef.current = true;
    connect();
    return () => {
      mountedRef.current = false;
      // An in-flight token refresh belongs to this socket only.
      socketIdRef.current += 1;
      // Retry budgets belong to this test and token; the next effect starts
      // over.
      authFailuresRef.current = 0;
      retriesRef.current = 0;
      clearTimeout(timerRef.current);
      if (socketRef.current) {
        socketRef.current.close();
        socketRef.current = null;
      }
    };
  }, [connect]);
};
