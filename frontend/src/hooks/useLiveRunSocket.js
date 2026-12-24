import { useCallback, useEffect, useRef, useState } from "react";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { openAuthenticatedSocket } from "src/components/websocket/open-authenticated-socket";
import {
  MAX_AUTH_FAILURES,
  getCurrentAccessToken,
  refreshRejectedSocketToken,
} from "src/components/websocket/socket-auth";
import { HOST_API } from "src/config-global";
import logger from "src/utils/logger";
import {
  LIVE_SOCKET_STATUS,
  LIVE_WS_AUTH_CLOSE_CODES,
  LIVE_WS_FRAME_TYPE,
  LIVE_WS_INITIAL_RETRY_MS,
  LIVE_WS_MAX_RETRY_MS,
} from "src/api/simulate-environments/liveRun.constants";

const LIVE_WS_UNAUTHORIZED_CLOSE_CODE = 4401;
const LIVE_WS_FORBIDDEN_CLOSE_CODE = 4403;
const LIVE_WS_FALLBACK_AUTH_CLOSE_CODES = new Set([
  LIVE_WS_UNAUTHORIZED_CLOSE_CODE,
  LIVE_WS_FORBIDDEN_CLOSE_CODE,
]);

/**
 * Builds the WebSocket path for a live simulation run stream.
 * Credentials travel via WebSocket subprotocol (`fi.auth.v1`), never query strings.
 * @param {string} executionId
 * @returns {?string}
 */
export function buildLiveRunSocketPath(executionId) {
  if (!executionId) return null;
  const encodedExecutionId = encodeURIComponent(String(executionId));
  return `/ws/simulate/runs/${encodedExecutionId}/`;
}

/**
 * Builds the uncredentialed WebSocket URL for a live simulation run stream.
 * @param {string} executionId
 * @param {string} [hostApi]
 * @returns {?string}
 */
export function buildLiveRunSocketUrl(executionId, hostApi = HOST_API) {
  const socketPath = buildLiveRunSocketPath(executionId);
  if (!socketPath || !hostApi) return null;
  const isSecure = hostApi.startsWith("https://");
  const wsHost = hostApi.replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const protocol = isSecure ? "wss" : "ws";
  return `${protocol}://${wsHost}${socketPath}`;
}

/**
 * Manages the server-to-client WebSocket lifecycle for `/ws/simulate/runs/{executionId}/`.
 * Authenticates via WebSocket subprotocol (`fi.auth.v1` + `bearer.<token>`), refreshes
 * rejected tokens on 4401, keeps REST fallback polling active while disconnected or on
 * 4401/4403, and stops permanently without polling on 4001/4002/1008 policy/revocation closes.
 *
 * @param {?string} executionId
 * @param {{
 *   enabled?: boolean,
 *   onEvent?: (event: Object, frame: Object) => void,
 *   onResync?: () => void,
 *   onOpen?: (meta: { isReconnect: boolean, recoveredFromFailure: boolean }) => void,
 *   onAuthError?: (code: number) => void,
 * }} [options]
 * @returns {{
 *   status: string,
 *   isConnected: boolean,
 *   isFallbackPolling: boolean,
 *   authErrorCode: ?number,
 * }}
 */
export function useLiveRunSocket(
  executionId,
  { enabled = true, onEvent, onResync, onOpen, onAuthError } = {},
) {
  const { user } = useSafeAuthContext();
  const contextToken = user?.accessToken ?? null;
  const hasActiveToken = Boolean(getCurrentAccessToken(contextToken));

  const socketRef = useRef(null);
  const timerRef = useRef(null);
  const retriesRef = useRef(0);
  const authFailuresRef = useRef(0);
  const socketIdRef = useRef(0);
  const refreshingRef = useRef(null);
  const contextTokenRef = useRef(null);
  const hasOpenedRef = useRef(false);
  const mountedRef = useRef(true);
  const connectRef = useRef(null);

  const onEventRef = useRef(onEvent);
  const onResyncRef = useRef(onResync);
  const onOpenRef = useRef(onOpen);
  const onAuthErrorRef = useRef(onAuthError);
  onEventRef.current = onEvent;
  onResyncRef.current = onResync;
  onOpenRef.current = onOpen;
  onAuthErrorRef.current = onAuthError;

  const [status, setStatus] = useState(LIVE_SOCKET_STATUS.IDLE);
  const [fallbackActive, setFallbackActive] = useState(false);
  const [authErrorCode, setAuthErrorCode] = useState(null);

  const closeActiveSocket = useCallback(() => {
    socketIdRef.current += 1;
    refreshingRef.current = null;
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    const activeSocket = socketRef.current;
    // Detach before closing so synchronous or async onclose handlers ignore teardown.
    socketRef.current = null;
    if (activeSocket) {
      activeSocket.close();
    }
  }, []);

  const refreshTokenThenReconnect = useCallback(
    async (rejectedToken, socketId, closeCode) => {
      if (refreshingRef.current === socketId) return;

      refreshingRef.current = socketId;
      let canRetry = false;
      try {
        canRetry = await refreshRejectedSocketToken(
          rejectedToken,
          contextTokenRef.current,
          () => mountedRef.current && socketIdRef.current === socketId,
          timerRef,
        );
      } finally {
        if (refreshingRef.current === socketId) {
          refreshingRef.current = null;
        }
      }

      if (!mountedRef.current || socketIdRef.current !== socketId) return;

      if (!canRetry) {
        authFailuresRef.current = MAX_AUTH_FAILURES;
        logger.warn("Live run WebSocket token refresh unavailable", {
          code: closeCode,
        });
        setStatus(LIVE_SOCKET_STATUS.AUTH_ERROR);
        setFallbackActive(true);
        setAuthErrorCode(closeCode);
        onAuthErrorRef.current?.(closeCode);
        return;
      }

      if (socketRef.current) return;

      const delay = Math.min(
        LIVE_WS_INITIAL_RETRY_MS *
          2 ** Math.max(0, authFailuresRef.current - 1),
        LIVE_WS_MAX_RETRY_MS,
      );
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        connectRef.current?.();
      }, delay);
    },
    [],
  );

  const connect = useCallback(() => {
    if (contextTokenRef.current !== contextToken) {
      authFailuresRef.current = 0;
      contextTokenRef.current = contextToken;
    }

    const token = getCurrentAccessToken(contextToken);
    if (!enabled || !executionId || !token || !mountedRef.current) return;

    if (authFailuresRef.current >= MAX_AUTH_FAILURES) return;

    if (
      socketRef.current &&
      (socketRef.current.readyState === WebSocket.CONNECTING ||
        socketRef.current.readyState === WebSocket.OPEN)
    ) {
      return;
    }

    const socketPath = buildLiveRunSocketPath(executionId);
    if (!socketPath || !HOST_API) return;

    if (typeof WebSocket !== "function") {
      logger.warn("Live run WebSocket API unavailable");
      setStatus(LIVE_SOCKET_STATUS.DISCONNECTED);
      setFallbackActive(true);
      return;
    }

    if (
      !hasOpenedRef.current &&
      retriesRef.current === 0 &&
      authFailuresRef.current === 0
    ) {
      setStatus(LIVE_SOCKET_STATUS.CONNECTING);
    }

    const scheduleReconnect = () => {
      setStatus(LIVE_SOCKET_STATUS.RECONNECTING);
      setFallbackActive(true);
      if (!mountedRef.current) return;
      const delay = Math.min(
        LIVE_WS_INITIAL_RETRY_MS * 2 ** retriesRef.current,
        LIVE_WS_MAX_RETRY_MS,
      );
      retriesRef.current += 1;
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        connectRef.current?.();
      }, delay);
    };

    let socket;
    try {
      socket = openAuthenticatedSocket(socketPath, token);
    } catch (error) {
      logger.warn("Live run WebSocket connection failed", error);
      scheduleReconnect();
      return;
    }

    socketIdRef.current += 1;
    const socketId = socketIdRef.current;
    socketRef.current = socket;

    socket.onopen = () => {
      if (socketRef.current !== socket || !mountedRef.current) return;
      const isReconnect = hasOpenedRef.current;
      const recoveredFromFailure =
        isReconnect || retriesRef.current > 0 || authFailuresRef.current > 0;
      hasOpenedRef.current = true;
      retriesRef.current = 0;
      setStatus(LIVE_SOCKET_STATUS.CONNECTED);
      setFallbackActive(false);
      setAuthErrorCode(null);
      onOpenRef.current?.({ isReconnect, recoveredFromFailure });
    };

    socket.onmessage = (messageEvent) => {
      if (socketRef.current !== socket || !mountedRef.current) return;
      // Only a server frame proves the token was accepted (handshake accepts before 4401 close).
      authFailuresRef.current = 0;
      let parsed;
      try {
        parsed = JSON.parse(messageEvent.data);
      } catch {
        logger.warn("Live run WebSocket received non-JSON frame");
        return;
      }
      if (!parsed || typeof parsed !== "object") return;
      if (parsed.type === LIVE_WS_FRAME_TYPE.EVENT) {
        if (parsed.event && typeof parsed.event === "object") {
          onEventRef.current?.(parsed.event, parsed);
        }
        return;
      }
      if (parsed.type === LIVE_WS_FRAME_TYPE.RESYNC) {
        onResyncRef.current?.();
      }
    };

    socket.onerror = () => {
      if (socketRef.current !== socket || !mountedRef.current) return;
      logger.warn("Live run WebSocket error");
      setFallbackActive(true);
    };

    socket.onclose = (closeEvent) => {
      if (socketRef.current !== socket) return;
      socketRef.current = null;
      if (!mountedRef.current) return;

      if (closeEvent.code === LIVE_WS_UNAUTHORIZED_CLOSE_CODE) {
        authFailuresRef.current += 1;
        setFallbackActive(true);
        if (authFailuresRef.current >= MAX_AUTH_FAILURES) {
          logger.warn("Live run WebSocket auth retries exhausted", {
            code: closeEvent.code,
          });
          setStatus(LIVE_SOCKET_STATUS.AUTH_ERROR);
          setAuthErrorCode(closeEvent.code);
          onAuthErrorRef.current?.(closeEvent.code);
          return;
        }
        setStatus(LIVE_SOCKET_STATUS.RECONNECTING);
        refreshTokenThenReconnect(token, socketId, closeEvent.code);
        return;
      }

      if (LIVE_WS_AUTH_CLOSE_CODES.has(closeEvent.code)) {
        const keepFallbackPolling = LIVE_WS_FALLBACK_AUTH_CLOSE_CODES.has(
          closeEvent.code,
        );
        logger.warn("Live run WebSocket auth/policy close", {
          code: closeEvent.code,
        });
        setStatus(LIVE_SOCKET_STATUS.AUTH_ERROR);
        setFallbackActive(keepFallbackPolling);
        setAuthErrorCode(closeEvent.code);
        onAuthErrorRef.current?.(closeEvent.code);
        return;
      }

      scheduleReconnect();
    };
  }, [contextToken, enabled, executionId, refreshTokenThenReconnect]);

  connectRef.current = connect;

  useEffect(() => {
    mountedRef.current = true;
    retriesRef.current = 0;
    authFailuresRef.current = 0;
    hasOpenedRef.current = false;

    if (!enabled || !executionId || !hasActiveToken) {
      closeActiveSocket();
      setStatus(LIVE_SOCKET_STATUS.IDLE);
      setFallbackActive(false);
      setAuthErrorCode(null);
      return undefined;
    }

    connect();

    return () => {
      mountedRef.current = false;
      closeActiveSocket();
    };
  }, [
    closeActiveSocket,
    connect,
    contextToken,
    enabled,
    executionId,
    hasActiveToken,
  ]);

  return {
    status,
    isConnected: status === LIVE_SOCKET_STATUS.CONNECTED,
    isFallbackPolling:
      Boolean(enabled && executionId) &&
      fallbackActive &&
      status !== LIVE_SOCKET_STATUS.CONNECTED &&
      (status !== LIVE_SOCKET_STATUS.AUTH_ERROR ||
        LIVE_WS_FALLBACK_AUTH_CLOSE_CODES.has(authErrorCode)),
    authErrorCode,
  };
}
