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
// A socket that stayed open this long before it closed was a working
// connection, so the next reconnect starts again from the base delay.
const STABLE_CONNECTION_MS = 10000;

// Exponential back-off, capped.
const backoffDelay = (attempt) =>
  Math.min(RECONNECT_BASE_DELAY * 2 ** attempt, MAX_RECONNECT_DELAY);

/**
 * Opens a dedicated WebSocket to `ws/simulation-updates/` for the given
 * testId and invokes `onUpdate` whenever a `simulation_update` message
 * arrives.  Auto-reconnects on close with exponential back-off.
 *
 * The access token travels in the subprotocol offer, never in the URL. The
 * socket offers this tab's own token from the auth context; after the server
 * rejects it, the token the REST client stored.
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
  const timerRef = useRef(null);
  // Track whether the hook is still mounted
  const mountedRef = useRef(true);
  const connectRef = useRef(null);
  const contextTokenRef = useRef(null);
  // Whether the server rejected this tab's context token. The REST client
  // refreshes the token in storage only, so later attempts offer the stored
  // token; the tab's account entry in the offer lets the server refuse it
  // (4001) when another tab stored another account's token.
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
      // while the refresh ran; this refresh no longer decides anything.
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

  const connect = useCallback(() => {
    // The auth context decides whether there is a session, and its token is
    // this tab's own: the socket offers it, not the token shared by every tab
    // in storage, until the server rejects it.
    const contextToken = user?.accessToken;
    if (!contextToken || !testId) return;
    if (contextTokenRef.current !== contextToken) {
      // A new sign-in starts with a full budget of token rejections.
      authFailuresRef.current = 0;
      contextTokenRejectedRef.current = false;
      contextTokenRef.current = contextToken;
    }

    // The server kept rejecting the token. A new token, or a switch to another
    // test, restores the budget.
    if (authFailuresRef.current >= MAX_AUTH_FAILURES) return;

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
    const ws = openAuthenticatedSocket("/ws/simulation-updates/", token, {
      test_id: testId,
    });
    socketIdRef.current += 1;
    const socketId = socketIdRef.current;
    socketRef.current = ws;
    let openedAt = null;

    ws.onopen = () => {
      // The server can accept the handshake and then close with a code, so
      // opening alone leaves the back-off as it is.
      openedAt = Date.now();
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

      // Auth-related errors: do NOT retry
      if ([4001, 4401, 4403, 1008].includes(event.code)) {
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
  }, [user?.accessToken, testId, scheduleReconnect, refreshThenReconnect]);

  useEffect(() => {
    connectRef.current = connect;
    mountedRef.current = true;
    connect();
    return () => {
      mountedRef.current = false;
      clearTimeout(timerRef.current);
      timerRef.current = null;
      // A refresh still running belongs to the old socket; invalidate it.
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
