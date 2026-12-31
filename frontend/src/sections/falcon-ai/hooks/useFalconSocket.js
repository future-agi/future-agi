import { useEffect, useRef, useCallback } from "react";
import { useAuthContext } from "src/auth/hooks";
import { requestWebSocketUrl } from "src/components/websocket/use-socket";
import {
  MAX_SOCKET_FAILURES,
  useSocketResume,
  useSocketSessionToken,
} from "src/components/websocket/socket-recovery";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  AUTH_REJECTED_CLOSE_CODE,
  MAX_AUTH_FAILURES,
  getCurrentAccessToken,
  notifyAccountSwitchedClose,
  refreshRejectedSocketToken,
} from "src/components/websocket/socket-auth";
import useFalconStore from "../store/useFalconStore";
import { getConversation } from "./useFalconAPI";

const RECONNECT_BASE_DELAY = 1000;
const MAX_RECONNECT_DELAY = 30000;

// The server refused the connection itself (signed out, no organization,
// feature not available, organization mismatch, no workspace access,
// policy). Reconnecting gets the same answer, so stop until the hook
// reconnects for a new token or workspace. 4003 is a rejected token and has
// its own refresh path below.
const FALCON_NO_RETRY_CLOSE_CODES = new Set([
  4001, 4002, 4401, 4402, 4403, 4404, 1008,
]);

// Exponential backoff, capped. Token rejections back off on their own count:
// only a server frame other than the upgrade-required notice establishes that
// the connection was usable.
const backoffDelay = (attempt) =>
  Math.min(RECONNECT_BASE_DELAY * 2 ** attempt, MAX_RECONNECT_DELAY);

// Loads a chat's messages again, unless another chat was opened or the next
// message is already on its way.
const reloadMessages = async (falconStore, conversationId) => {
  const { selectionToken } = falconStore.getState();
  try {
    const data = await getConversation(conversationId);
    const store = falconStore.getState();
    if (
      store.currentConversationId !== conversationId ||
      store.selectionToken !== selectionToken ||
      store.isStreaming
    )
      return;
    const conversation = data.result || data;
    store.setMessages(
      (conversation.messages || []).map((m) => ({
        ...m,
        tool_calls: m.tool_calls || [],
        completion_card: m.completion_card || null,
      })),
    );
  } catch {
    // The reply shows when the chat is opened again.
  }
};

/**
 * WebSocket hook for Falcon AI streaming chat.
 * Follows the same reconnection pattern as use-simulation-socket.js.
 *
 * Usage:
 *   const { sendChat, sendStop, sendFeedback } = useFalconSocket();
 *
 * `onWidgetRender(data)` receives Imagine widget events. Replies come back on
 * the socket that sent the request, so only the Imagine chat that asked gets
 * them; a socket without the callback ignores them.
 */
export const useFalconSocket = ({
  onWidgetRender,
  store: falconStore = useFalconStore,
} = {}) => {
  const { user } = useAuthContext();
  const sessionToken = useSocketSessionToken(user?.accessToken);
  const { currentWorkspaceId } = useWorkspace();
  const socketRef = useRef(null);
  const retriesRef = useRef(0);
  const timerRef = useRef(null);
  const pingRef = useRef(null);
  const mountedRef = useRef(true);
  const pendingRef = useRef(false);
  const connectRef = useRef(null);
  const contextTokenRef = useRef(null);
  const authFailuresRef = useRef(0);
  // Each socket gets an id; a token refresh only acts for the socket whose
  // rejection started it, and only while no newer socket has been opened.
  const socketIdRef = useRef(0);
  const refreshingRef = useRef(null);
  const pendingPayloadsRef = useRef([]);
  const lastSeqByConversationRef = useRef({});
  const stoppedMessageIdsRef = useRef(new Set());
  // Held in a ref so a new callback each render does not reopen the socket.
  const onWidgetRenderRef = useRef(onWidgetRender);
  useEffect(() => {
    onWidgetRenderRef.current = onWidgetRender;
  }, [onWidgetRender]);

  const {
    appendTextDelta,
    addToolCall,
    updateToolCall,
    updateMessage,
    setStreaming,
    setActiveSkill,
  } = falconStore.getState();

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
      // workspace switch); its own close decides whether to reconnect.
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

  const connect = useCallback(async () => {
    // The context token gates the connection; the stored token is the one the
    // REST client keeps current, so it is the one the socket sends.
    const contextToken = sessionToken;
    if (!contextToken || !mountedRef.current || pendingRef.current) return;
    if (contextTokenRef.current !== contextToken) {
      // A new sign-in gets a fresh budget of token rejections.
      authFailuresRef.current = 0;
      retriesRef.current = 0;
      contextTokenRef.current = contextToken;
    }
    const token = getCurrentAccessToken(contextToken);

    // The server keeps rejecting the token; only a new token reconnects.
    if (
      authFailuresRef.current >= MAX_AUTH_FAILURES ||
      retriesRef.current >= MAX_SOCKET_FAILURES
    )
      return;

    // Don't open a second socket if one is already connecting/open
    if (
      socketRef.current &&
      (socketRef.current.readyState === WebSocket.CONNECTING ||
        socketRef.current.readyState === WebSocket.OPEN)
    ) {
      return;
    }

    socketIdRef.current += 1;
    const socketId = socketIdRef.current;
    pendingRef.current = true;
    let ws;
    try {
      const query = currentWorkspaceId
        ? { workspace_id: currentWorkspaceId }
        : {};
      const url = await requestWebSocketUrl(token, "/ws/falcon-ai/", query);
      if (!mountedRef.current || socketIdRef.current !== socketId) return;
      ws = new WebSocket(url);
    } catch (err) {
      if (mountedRef.current && socketIdRef.current === socketId) {
        if (err?.retryable === false) {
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

    ws.onopen = () => {
      // Keep connection alive — proxies/load balancers drop idle WebSockets after ~100s
      clearInterval(pingRef.current);
      pingRef.current = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 30000);

      if (pendingPayloadsRef.current.length > 0) {
        const queued = pendingPayloadsRef.current.splice(0);
        queued.forEach((p) => {
          try {
            ws.send(JSON.stringify(p));
          } catch {
            // ignore closed socket
          }
        });
      }
      // On reconnect, check if there is an active stream to resume
      const store = falconStore.getState();
      if (store.currentConversationId && store.isStreaming) {
        ws.send(
          JSON.stringify({
            type: "reconnect",
            conversation_id: store.currentConversationId,
            last_seq:
              lastSeqByConversationRef.current[store.currentConversationId] ||
              0,
          }),
        );
      }
    };

    ws.onmessage = (event) => {
      let parsed = null;
      try {
        parsed = JSON.parse(event.data);
      } catch {
        // Not JSON; it still counts as a server frame below.
      }

      // The upgrade-required notice is sent just before the server closes the
      // connection, so it does not show the connection is usable and leaves
      // the back-off as it is.
      if (parsed?.upgrade_required === true) return;

      // Any other server frame (including the ping's pong) means the token
      // was accepted; "open" alone does not, as the server accepts first.
      retriesRef.current = 0;
      authFailuresRef.current = 0;
      try {
        const { type, data, seq } = parsed;

        // Filter: ignore events from a different conversation
        if (data?.conversation_id) {
          const store = falconStore.getState();
          if (
            store.currentConversationId &&
            data.conversation_id !== store.currentConversationId
          ) {
            // Event belongs to a different conversation — ignore it
            return;
          }
        }

        // Deduplicate sequenced stream events across reconnect replay and live fan-out
        if (typeof seq === "number" && seq > 0) {
          const seqConvId =
            data?.conversation_id ||
            falconStore.getState().currentConversationId;
          if (seqConvId) {
            const seenSeq = lastSeqByConversationRef.current[seqConvId] || 0;
            if (seq <= seenSeq) {
              return;
            }
            lastSeqByConversationRef.current[seqConvId] = seq;
          }
        }

        // Map backend message_id to frontend's placeholder message
        // Frontend creates "assistant-<timestamp>", backend sends "<uuid>"
        if (data?.message_id) {
          const store = falconStore.getState();
          if (
            store.streamingMessageId &&
            store.streamingMessageId !== data.message_id
          ) {
            // Update the placeholder message ID to match backend
            updateMessage(store.streamingMessageId, { id: data.message_id });
            setStreaming(true, data.message_id);
          }
        }

        switch (type) {
          case "text_delta":
            appendTextDelta(data.message_id, data.delta);
            break;

          case "tool_call_start":
            addToolCall(data.message_id, {
              call_id: data.call_id,
              tool_name: data.tool_name,
              tool_description: data.tool_description,
              params: data.params,
              status: "running",
              step: data.step,
              result_summary: null,
              result_full: null,
            });
            break;

          case "tool_call_result":
            updateToolCall(data.message_id, data.call_id, {
              status: data.status,
              result_summary: data.result_summary,
              result_full: data.result_full,
            });
            break;

          case "iteration_start":
            updateMessage(data.message_id, {
              currentIteration: data.iteration,
              maxIterations: data.max_iterations,
            });
            break;

          case "completion":
            updateMessage(data.message_id, {
              completion_card: data.completion_card,
            });
            break;

          case "done": {
            setStreaming(false);
            // A chat opened again while its reply was being written holds no
            // message for it, so none of its text was shown. The server saves
            // the reply before it sends "done".
            const { currentConversationId, messages } = falconStore.getState();
            if (
              data?.message_id &&
              data.conversation_id === currentConversationId &&
              !messages.some((m) => m.id === data.message_id)
            ) {
              reloadMessages(falconStore, currentConversationId);
            }
            break;
          }

          case "stopped": {
            // User clicked stop — clear streaming state so they can send new messages
            setStreaming(false);
            break;
          }

          case "cancelled": {
            // Agent was cancelled (server-side) — same as stopped
            setStreaming(false);
            break;
          }

          case "title_generated": {
            const store = falconStore.getState();
            const convId = data.conversation_id;
            const title = data.title;
            if (convId && title) {
              const updated = (store.conversations || []).map((c) =>
                c.id === convId ? { ...c, title } : c,
              );
              store.setConversations(updated);
              document.title = `${title} | Chat`;
            }
            break;
          }

          case "error": {
            const store = falconStore.getState();
            const isCurrentConversation =
              data?.conversation_id &&
              data.conversation_id === store.currentConversationId;
            const messageId =
              data?.message_id ||
              (isCurrentConversation ? store.streamingMessageId : null);

            // Unscoped errors must not stop or annotate an unrelated reply.
            if (!messageId) break;

            setStreaming(false);
            updateMessage(messageId, {
              error: data?.error || data?.message || "An error occurred",
            });
            break;
          }

          case "file_notices": {
            // The server could not load (or skipped) some attachments of the
            // message just sent. Flag them on that message's chips now, so the
            // warning shows in this turn and not only after a reload.
            const store = falconStore.getState();
            const notices = data?.files;
            if (
              !notices ||
              typeof notices !== "object" ||
              data.conversation_id !== store.currentConversationId
            ) {
              break;
            }
            const messages = store.messages || [];
            for (let i = messages.length - 1; i >= 0; i -= 1) {
              const msg = messages[i];
              if (msg.role !== "user") continue;
              if (!(msg.files || []).some((f) => notices[f.id])) continue;
              updateMessage(msg.id, {
                files: msg.files.map((f) => {
                  const notice = notices[f.id];
                  if (!notice) return f;
                  return {
                    ...f,
                    ...(notice.load_error ? { load_error: true } : {}),
                    ...(notice.skipped ? { skipped: true } : {}),
                  };
                }),
              });
              break;
            }
            break;
          }

          case "skill_activated":
            if (data.skill) {
              setActiveSkill(data.skill);
            }
            break;

          case "reconnect_status":
            if (data.status === "running") {
              // Stream is still active — replayed events will follow, then live events
              setStreaming(true, falconStore.getState().streamingMessageId);
            } else if (data.status === "done") {
              // Stream completed while disconnected — events will replay, then done
              // (the "done" event is part of the buffered events)
            } else if (data.status === "none" || data.status === "cancelled") {
              // No active stream — stop any loading indicators
              setStreaming(false);
            }
            break;

          case "navigate":
            // Agent wants to navigate the user to a page
            if (data.path) {
              falconStore.getState().setPendingNavigation(data.path);
            }
            break;

          case "widget_render":
            // Ignore late frames from a stopped run and frames after unmount.
            if (
              data?.message_id &&
              stoppedMessageIdsRef.current.has(data.message_id)
            ) {
              break;
            }
            if (mountedRef.current) onWidgetRenderRef.current?.(data);
            break;

          default:
            break;
        }
      } catch {
        // ignore non-JSON and frames without an object payload
      }
    };

    ws.onerror = () => {
      // errors are handled via onclose
    };

    ws.onclose = (event) => {
      clearInterval(pingRef.current);
      if (socketRef.current !== ws) return;
      socketRef.current = null;

      // Refusals - do NOT retry; end any active client stream before returning
      if (FALCON_NO_RETRY_CLOSE_CODES.has(event.code)) {
        if (mountedRef.current) {
          notifyAccountSwitchedClose(event);
        }
        setStreaming(false);
        return;
      }

      if (!mountedRef.current) return;

      if (event.code === AUTH_REJECTED_CLOSE_CODE) {
        authFailuresRef.current += 1;
        if (authFailuresRef.current >= MAX_AUTH_FAILURES) return;
        refreshTokenThenReconnect(token, socketId);
        return;
      }

      scheduleReconnect(backoffDelay(retriesRef.current));
      retriesRef.current += 1;
    };
  }, [
    sessionToken,
    currentWorkspaceId,
    scheduleReconnect,
    refreshTokenThenReconnect,
    appendTextDelta,
    addToolCall,
    updateToolCall,
    updateMessage,
    setStreaming,
    setActiveSkill,
    falconStore,
  ]);

  useSocketResume(() => {
    if (socketRef.current?.readyState === WebSocket.OPEN || pendingRef.current)
      return;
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
      socketIdRef.current += 1;
      pendingRef.current = false;
      clearTimeout(timerRef.current);
      clearInterval(pingRef.current);
      if (socketRef.current) {
        socketRef.current.close();
        socketRef.current = null;
      }
    };
  }, [connect]);

  const sendChat = useCallback(
    (message, conversationId, context, fileIds) => {
      const store = falconStore.getState();
      const selectedCtx = store.selectedContext;
      const activeSkill = store.activeSkill;

      // Build the context payload — override page if user chose a specific context.
      // An Imagine chat keeps its page, which is what offers the widget tool, and
      // sends the choice beside it.
      const contextKey = context?.page === "imagine" ? "focus" : "page";
      const contextPayload =
        selectedCtx && selectedCtx !== "auto"
          ? { ...context, [contextKey]: selectedCtx }
          : context;

      const payload = {
        type: "chat",
        message,
        conversation_id: conversationId,
        context: contextPayload,
        file_ids: fileIds || [],
      };

      if (activeSkill) {
        payload.skill_id = activeSkill.id;
      }

      if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
        if (conversationId) {
          lastSeqByConversationRef.current[conversationId] = 0;
        }
        socketRef.current.send(JSON.stringify(payload));
        return true;
      }
      return false;
    },
    [falconStore],
  );

  const sendActivateSkill = useCallback((skillId) => {
    if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
      socketRef.current.send(
        JSON.stringify({ type: "activate_skill", skill_id: skillId }),
      );
    }
  }, []);

  const sendStop = useCallback(() => {
    const { currentConversationId: conversationId, streamingMessageId } =
      falconStore.getState();
    if (streamingMessageId) {
      stoppedMessageIdsRef.current.add(streamingMessageId);
    }
    if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
      const payload = conversationId
        ? { type: "stop", conversation_id: conversationId }
        : { type: "stop" };
      socketRef.current.send(JSON.stringify(payload));
      return;
    }
    // Only clear locally when no open socket can deliver a server acknowledgement.
    falconStore.getState().setStreaming(false);
  }, [falconStore]);

  const sendFeedback = useCallback((messageId, feedback) => {
    if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
      socketRef.current.send(
        JSON.stringify({
          type: "feedback",
          message_id: messageId,
          // Taking a vote back sends none: the server stores that as "".
          feedback: feedback ?? "",
        }),
      );
    }
  }, []);

  const sendReconnect = useCallback((conversationId) => {
    if (!conversationId) return false;
    if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
      socketRef.current.send(
        JSON.stringify({
          type: "reconnect",
          conversation_id: conversationId,
          last_seq: lastSeqByConversationRef.current[conversationId] || 0,
        }),
      );
      return true;
    }
    return false;
  }, []);

  return { sendChat, sendStop, sendFeedback, sendActivateSkill, sendReconnect };
};

export default useFalconSocket;
