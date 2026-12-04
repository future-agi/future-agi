import { useCallback, useEffect, useRef, useState } from "react";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { getCurrentAccessToken } from "src/components/websocket/socket-auth";
import { HOST_API } from "src/config-global";
import logger from "src/utils/logger";
import {
  LIVE_SOCKET_STATUS,
  LIVE_WS_AUTH_CLOSE_CODES,
  LIVE_WS_FRAME_TYPE,
  LIVE_WS_INITIAL_RETRY_MS,
  LIVE_WS_MAX_RETRY_MS,
} from "src/api/simulate-environments/liveRun.constants";

/**
 * Builds the authenticated WebSocket URL for a live simulation run stream.
 * @param {string} executionId
 * @param {string} token
 * @param {string} [hostApi]
 * @returns {?string}
 */
export function buildLiveRunSocketUrl(executionId, token, hostApi = HOST_API) {
  if (!executionId || !token || !hostApi) return null;
  const isSecure = hostApi.startsWith("https://");
  const wsHost = hostApi.replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const protocol = isSecure ? "wss" : "ws";
  const encodedExecutionId = encodeURIComponent(String(executionId));
  const encodedToken = encodeURIComponent(String(token));
  return `${protocol}://${wsHost}/ws/simulate/runs/${encodedExecutionId}/?token=${encodedToken}`;
}

/**
 * Manages the server-to-client WebSocket lifecycle for `/ws/simulate/runs/{executionId}/`.
 * Reconnects with exponential back-off on transient failures, stops permanently on
 * auth/policy close codes (4001/4401/4403/1008), and signals fallback polling while
 * disconnected.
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
  const activeToken = getCurrentAccessToken(contextToken);

  const socketRef = useRef(null);
  const timerRef = useRef(null);
  const retriesRef = useRef(0);
  const hasOpenedRef = useRef(false);
  const mountedRef = useRef(true);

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

  const connect = useCallback(() => {
    const token = getCurrentAccessToken(contextToken);
    if (!enabled || !executionId || !token || !mountedRef.current) return;

    if (
      socketRef.current &&
      (socketRef.current.readyState === WebSocket.CONNECTING ||
        socketRef.current.readyState === WebSocket.OPEN)
    ) {
      return;
    }

    const socketUrl = buildLiveRunSocketUrl(executionId, token);
    if (!socketUrl) return;

    if (typeof WebSocket !== "function") {
      logger.warn("Live run WebSocket API unavailable");
      setStatus(LIVE_SOCKET_STATUS.DISCONNECTED);
      setFallbackActive(true);
      return;
    }

    if (!hasOpenedRef.current && retriesRef.current === 0) {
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
        connect();
      }, delay);
    };

    let socket;
    try {
      socket = new WebSocket(socketUrl);
    } catch (error) {
      logger.warn("Live run WebSocket connection failed", error);
      scheduleReconnect();
      return;
    }

    socketRef.current = socket;

    socket.onopen = () => {
      if (socketRef.current !== socket || !mountedRef.current) return;
      const isReconnect = hasOpenedRef.current;
      const recoveredFromFailure = isReconnect || retriesRef.current > 0;
      hasOpenedRef.current = true;
      retriesRef.current = 0;
      setStatus(LIVE_SOCKET_STATUS.CONNECTED);
      setFallbackActive(false);
      setAuthErrorCode(null);
      onOpenRef.current?.({ isReconnect, recoveredFromFailure });
    };

    socket.onmessage = (messageEvent) => {
      if (socketRef.current !== socket || !mountedRef.current) return;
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

      if (LIVE_WS_AUTH_CLOSE_CODES.has(closeEvent.code)) {
        logger.warn("Live run WebSocket auth/policy close", {
          code: closeEvent.code,
        });
        setStatus(LIVE_SOCKET_STATUS.AUTH_ERROR);
        setFallbackActive(false);
        setAuthErrorCode(closeEvent.code);
        onAuthErrorRef.current?.(closeEvent.code);
        return;
      }

      scheduleReconnect();
    };
  }, [contextToken, enabled, executionId]);

  useEffect(() => {
    mountedRef.current = true;
    retriesRef.current = 0;
    hasOpenedRef.current = false;

    if (!enabled || !executionId || !activeToken) {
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
  }, [activeToken, closeActiveSocket, connect, enabled, executionId]);

  return {
    status,
    isConnected: status === LIVE_SOCKET_STATUS.CONNECTED,
    isFallbackPolling:
      Boolean(enabled && executionId) &&
      fallbackActive &&
      status !== LIVE_SOCKET_STATUS.AUTH_ERROR &&
      status !== LIVE_SOCKET_STATUS.CONNECTED,
    authErrorCode,
  };
}
