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
import { ANSWER_TEXT, clickOutcome, isWaiting } from "../helpers/confirmation";
import {
  LAST_FRAMES,
  endTurn,
  isLate,
  isOtherTurn,
  newTurn,
  newTurnId,
} from "../helpers/turns";
import { announceToolDone } from "../helpers/falconChanges";
import { getConversation } from "./useFalconAPI";

// How long a typed message waits for the connection. A server that has just
// been started needs a few seconds.
const LONGEST_WAIT = 30000;
const RECONNECT_BASE_DELAY = 1000;
const STOP_WAITS = "Stopping as soon as the connection is back.";
const STOP_FAILED =
  "There is no connection to Falcon, so this answer could not be stopped. " +
  "Load the page again to see it.";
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

// Frames that write a reply. One for a reply that has no message here is kept.
const REPLY_FRAMES = new Set([
  "text_delta",
  "tool_call_start",
  "confirmation_required",
  "tool_call_result",
  "completion",
  "confirmation_question",
  "reply_restarted",
]);

const RUN_ENDS = new Set(["done", "stopped", "cancelled", "error"]);
// What a reconnect is told of a run that is over. Of a cancelled one the server
// says next how it ended: stopped, or its worker died.
const OVER = new Set(["done", "error"]);

const stopFrame = (conversationId, turnId) =>
  JSON.stringify({
    type: "stop",
    conversation_id: conversationId,
    ...(turnId ? { turn_id: turnId } : {}),
  });

// The replay that was asked for. This socket may also carry the run itself, whose
// new frames come before the replay and in the middle of it.
const newReplay = (after, token) => ({
  after,
  token, // the opening of the chat that asked
  count: null, // how many frames were promised, once the server answers
  until: null, // the highest number among them
  isLastOfRun: false,
  last: after,
  came: new Set(),
  promisedCame: 0,
  held: new Map(),
});

const turnsOf = (falconStore) => falconStore.getState().turns;

const isSending = ({ message }) => message.delivery === "sending";

// How many messages stand from this one on, 0 when it is not in the list.
const countFrom = (messages, id) => {
  const at = messages.findIndex((m) => m.id === id);
  return at < 0 ? 0 : messages.length - at;
};

// The questions asked here that the server does not have: the connection broke before
// they got there. Behind the last message that both know, it then has fewer
// questions than this page.
const lostQuestions = (shown, saved) => {
  const isSaved = (m) => saved.some(({ id }) => id === m.id);
  const known = [...shown].reverse().find(isSaved);
  const asked = (messages) =>
    messages
      .slice(messages.findIndex((m) => m.id === known?.id) + 1)
      .filter((m) => m.role === "user" && !m.delivery && !m.isUnsaved);
  return asked(shown).slice(asked(saved).length);
};

// Loads a chat's messages again, unless another chat was opened or the next
// message is already on its way. Returns whether the page is up to date then.
// What the server does not have stays: a question that got lost, and the reply
// `replyId` if the server has none to that question.
// With `questionOnly` they stay as they are, and only the server's word on the
// open question counts, unless another tab wrote behind a question shown here
// or a question is missing here.
// `click` is {question_id, reply}: a click whose run has ended.
const reloadMessages = async (
  falconStore,
  conversationId,
  {
    questionOnly = false,
    click = null,
    replyId = null,
    isNewest = () => true,
  } = {},
) => {
  const { selectionToken, messages: shown } = falconStore.getState();
  try {
    const data = await getConversation(conversationId);
    const store = falconStore.getState();
    if (
      store.currentConversationId !== conversationId ||
      store.selectionToken !== selectionToken ||
      store.isStreaming ||
      !isNewest()
    )
      return false;
    const conversation = data.result || data;
    const saved = conversation.messages || [];
    const question = conversation.open_confirmation;
    const showSaved = () =>
      store.setMessages(
        saved.map((m) => ({
          ...m,
          tool_calls: m.tool_calls || [],
          completion_card: m.completion_card || null,
        })),
        question,
      );
    if (questionOnly) {
      // An older server does not know the field.
      if (question === undefined || store.messages.length !== shown.length)
        return false;
      const asked = store.messages.filter((m) => m.confirmation);
      const isMissing =
        question &&
        !asked.some((m) => m.confirmation.question_id === question.question_id);
      const isBehind =
        countFrom(saved, asked[0]?.id) >
        countFrom(
          store.messages.filter((m) => !m.delivery),
          asked[0]?.id,
        );
      if (isMissing || isBehind) showSaved();
      else store.syncQuestion(question);

      const clicked = asked.find(
        (m) => m.confirmation.question_id === click?.question_id,
      );
      const result = saved.find(
        (m) => m.id === clicked?.id,
      )?.confirmation_result;
      // Still open: the click was not taken. No field: an older server.
      if (
        clicked &&
        result !== undefined &&
        question?.question_id !== click.question_id
      )
        store.endClick(
          clicked.id,
          clicked.confirmation,
          clickOutcome(result, click.reply),
        );
      return true;
    }
    const lost = lostQuestions(store.messages || [], saved);
    lost.forEach((m) => store.updateMessage(m.id, { isUnsaved: true }));
    if (
      replyId &&
      (lost.length || saved[saved.length - 1]?.role !== "assistant")
    )
      store.updateMessage(replyId, { isUnsaved: true });
    showSaved();
    return true;
  } catch {
    // The reply shows when the chat is opened again.
    return false;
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
 *
 * With `keepUnsent`, a message typed while there is no connection waits in the
 * chat and goes out once there is one. Without it (Imagine, whose trace may be
 * another one by then) `sendChat` returns false and nothing goes out later.
 */
export const useFalconSocket = ({
  onWidgetRender,
  keepUnsent = false,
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
  // The server has answered on this socket, so it takes messages.
  const isAcceptedRef = useRef(false);
  // Chats in which a message sent on this socket is still being answered.
  const runningRef = useRef(new Set());
  const replaysRef = useRef({}); // newReplay() by chat
  const stoppedMessageIdsRef = useRef(new Set());
  // The question clicked on, until the run of that click has ended.
  const clickedRef = useRef(null);
  const connectionLostRef = useRef(false);
  // The frames of a reply that has no message here: the page was loaded again
  // while it was being written. They show only if the server stops in it.
  const unshownRef = useRef({ id: null, frames: [] });
  // {token, replyId}: the opening of a chat whose saved messages could not be loaded
  // after a break.
  const behindRef = useRef(null);
  const loadsRef = useRef(0);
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

  // No connection comes any more by itself. What waited for one is told so.
  const giveUp = useCallback(() => {
    const {
      currentConversationId,
      selectionToken,
      isStreaming,
      streamingMessageId,
      failUnsent,
    } = falconStore.getState();
    failUnsent?.();
    if (
      isStreaming &&
      turnsOf(falconStore)[currentConversationId]?.isStopping
    ) {
      behindRef.current = {
        token: selectionToken,
        replyId: streamingMessageId,
      };
      setStreaming(false);
      updateMessage(streamingMessageId, { waiting: null, error: STOP_FAILED });
    }
  }, [falconStore, setStreaming, updateMessage]);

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
        giveUp();
        return;
      }

      // Unmounted, or the hook already reconnected while refreshing.
      if (!mountedRef.current || socketRef.current) return;
      scheduleReconnect(backoffDelay(authFailuresRef.current - 1));
    },
    [giveUp, scheduleReconnect],
  );

  // Sends the messages that waited for the connection, in order. Of one chat
  // only the first: the server would answer two at the same time.
  const sendUnsent = useCallback(() => {
    if (!isAcceptedRef.current) return;
    const { unsent, releaseMessage } = falconStore.getState();
    unsent?.filter(isSending).forEach(({ message, payload, workspaceId }) => {
      const conversationId = payload.conversation_id;
      if (
        socketRef.current?.readyState !== WebSocket.OPEN ||
        workspaceId !== currentWorkspaceId ||
        runningRef.current.has(conversationId)
      )
        return;
      releaseMessage(message.id);
      turnsOf(falconStore)[conversationId] = newTurn({ id: payload.turn_id });
      delete replaysRef.current[conversationId];
      runningRef.current.add(conversationId);
      socketRef.current.send(JSON.stringify(payload));
    });
  }, [falconStore, currentWorkspaceId]);

  // Someone waits: do not leave the next try to the back-off.
  const connectNow = useCallback(() => {
    if (
      socketRef.current ||
      pendingRef.current ||
      refreshingRef.current !== null
    )
      return;
    clearTimeout(timerRef.current);
    timerRef.current = null;
    if (retriesRef.current >= MAX_SOCKET_FAILURES) retriesRef.current = 0;
    connectRef.current?.();
  }, []);

  const waitForConnection = useCallback(
    (messageId) => {
      setTimeout(() => {
        const { unsent, failUnsent } = falconStore.getState();
        const entry = unsent.find(({ message }) => message.id === messageId);
        // Connected, it may only wait for the answer to the one before it.
        if (entry && !runningRef.current.has(entry.payload.conversation_id))
          failUnsent(messageId);
      }, LONGEST_WAIT);
      connectNow();
    },
    [falconStore, connectNow],
  );

  const writeReply = useCallback(
    (type, data) => {
      switch (type) {
        case "text_delta":
          appendTextDelta(data.message_id, data.delta);
          break;

        case "reply_restarted":
          falconStore.getState().takeBackText(data.message_id, data.content);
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

        case "confirmation_required":
          updateToolCall(data.message_id, data.call_id, {
            requires_confirmation: true,
          });
          break;

        case "tool_call_result":
          updateToolCall(data.message_id, data.call_id, {
            status: data.status,
            result_summary: data.result_summary,
            result_full: data.result_full,
          });
          break;

        case "completion":
          updateMessage(data.message_id, {
            completion_card: data.completion_card,
          });
          break;

        case "confirmation_question":
          falconStore.getState().askQuestion(data);
          break;

        default:
          break;
      }
    },
    [falconStore, appendTextDelta, addToolCall, updateToolCall, updateMessage],
  );

  // The server stopped in a reply that has no message here and is not saved:
  // show what it had written.
  const showUnsavedReply = useCallback(
    (id) => {
      const { currentConversationId, messages, addMessage } =
        falconStore.getState();
      addMessage({
        id,
        role: "assistant",
        content: "",
        created_at: new Date().toISOString(),
        isUnsaved: true,
      });
      const unshown = unshownRef.current;
      unshownRef.current = { id: null, frames: [] };
      if (unshown.id === id)
        unshown.frames.forEach(({ type, data }) => writeReply(type, data));
      // The question it answers is missing too: another tab asked it, or the
      // saved messages are still on their way.
      if (messages[messages.length - 1]?.role !== "user")
        reloadMessages(falconStore, currentConversationId);
    },
    [falconStore, writeReply],
  );

  // After a break nobody knows what the page has missed. What the server has saved
  // takes the place of what stands here.
  const loadSaved = useCallback(
    async (replyId) => {
      const { currentConversationId, selectionToken } = falconStore.getState();
      if (!currentConversationId) return;
      const behind = { token: selectionToken, replyId };
      behindRef.current = behind;
      loadsRef.current += 1;
      const load = loadsRef.current;
      const isUpToDate = await reloadMessages(
        falconStore,
        currentConversationId,
        { replyId, isNewest: () => load === loadsRef.current },
      );
      if (isUpToDate && behindRef.current === behind) behindRef.current = null;
    },
    [falconStore],
  );

  // Asks the server which question is open: another tab may have answered the
  // one here, or a newer one may have been asked while this tab was away.
  const checkQuestion = useCallback(
    (click) => {
      const { currentConversationId } = falconStore.getState();
      if (currentConversationId)
        reloadMessages(falconStore, currentConversationId, {
          questionOnly: true,
          click,
        });
    },
    [falconStore],
  );

  const checkWaitingQuestion = useCallback(() => {
    const { isStreaming, messages } = falconStore.getState();
    if (!isStreaming && messages?.some(isWaiting)) checkQuestion();
  }, [falconStore, checkQuestion]);

  // After a click, or a run cut short, only the server knows whether the
  // question is still open. After a break only the server knows the reply.
  const endRun = useCallback(
    ({ finished = false, messageId = null } = {}) => {
      const { currentConversationId, selectionToken, streamingMessageId } =
        falconStore.getState();
      const turn = turnsOf(falconStore)[currentConversationId];
      if (turn) turn.isStopping = false;
      setStreaming(false);
      const question_id = clickedRef.current;
      clickedRef.current = null;
      if (
        turn?.isBroken ||
        (selectionToken && behindRef.current?.token === selectionToken)
      ) {
        loadSaved(messageId || streamingMessageId);
      } else if (question_id) {
        const { messages } = falconStore.getState();
        const reply = messages.find((m) => m.id === messageId)?.content;
        checkQuestion({ question_id, reply });
      } else if (!finished) checkWaitingQuestion();
    },
    [falconStore, setStreaming, loadSaved, checkQuestion, checkWaitingQuestion],
  );

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") checkWaitingQuestion();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [checkWaitingQuestion]);

  // The frames to take now, in their order. Those of a chat whose replay is
  // still coming wait for the ones before them: taken at once, they would make
  // the replay look like something already seen.
  const inOrder = useCallback(
    (parsed) => {
      const { type, data, seq } = parsed || {};
      const chat = data?.conversation_id;
      const replay = replaysRef.current[chat];
      if (!replay) return [parsed];
      if (
        falconStore.getState().selectionToken !== replay.token ||
        turnsOf(falconStore)[chat]?.isOver
      ) {
        // The chat was left, or opened anew without asking for a replay. Or the
        // replay is of no use any more.
        delete replaysRef.current[chat];
        return [parsed];
      }
      const isStatus = type === "reconnect_status";
      const isNumbered = typeof seq === "number" && seq > 0;
      const isLast = LAST_FRAMES.has(type);
      if (isStatus) {
        replay.count = data.event_count || 0;
        replay.isLastOfRun = OVER.has(data.status);
        // An older server does not say it, and knows no missing numbers.
        replay.until = data.last_seq ?? replay.after + replay.count;
        replay.promisedCame = [...replay.came].filter(
          (number) => number <= replay.until,
        ).length;
      } else if (isNumbered) {
        if (seq > replay.last) replay.held.set(seq, parsed);
        if (seq > replay.after && !replay.came.has(seq)) {
          replay.came.add(seq);
          if (replay.until !== null && seq <= replay.until)
            replay.promisedCame += 1;
        }
      } else if (!isLast) return [parsed];

      const ready = [];
      while (replay.count !== null && replay.held.has(replay.last + 1)) {
        replay.last += 1;
        ready.push(replay.held.get(replay.last));
        replay.held.delete(replay.last);
      }
      if (
        isLast ||
        (replay.count !== null && replay.promisedCame >= replay.count)
      ) {
        const rest = [...replay.held.keys()].sort((a, b) => a - b);
        ready.push(...rest.map((number) => replay.held.get(number)));
        delete replaysRef.current[chat];
        if (replay.isLastOfRun && replay.count)
          ready.push({ type: "replay_end", data });
      }
      if (isStatus) return [parsed, ...ready];
      return isNumbered ? ready : [...ready, parsed];
    },
    [falconStore],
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
    ) {
      giveUp();
      return;
    }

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
    isAcceptedRef.current = false;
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
          giveUp();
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

      // On reconnect, check if there is an active stream to resume
      const store = falconStore.getState();
      const waiting = store.unsent?.filter(isSending) || [];
      // An open socket may still be refused. The answer to a ping shows that
      // it is not, and only then the waiting messages go out.
      if (waiting.length) ws.send(JSON.stringify({ type: "ping" }));
      if (
        store.currentConversationId &&
        store.isStreaming &&
        !waiting.some((entry) => entry.replyId === store.streamingMessageId)
      ) {
        const chat = store.currentConversationId;
        const turns = turnsOf(falconStore);
        if (!turns[chat] || turns[chat].isOver) turns[chat] = newTurn();
        const turn = turns[chat];
        turn.isBroken = true;
        replaysRef.current[chat] = newReplay(turn.last, store.selectionToken);
        ws.send(
          JSON.stringify({
            type: "reconnect",
            conversation_id: chat,
            last_seq: turn.last,
            ...(turn.id ? { turn_id: turn.id } : {}),
          }),
        );
      } else if (
        store.selectionToken &&
        behindRef.current?.token === store.selectionToken
      ) {
        loadSaved(behindRef.current.replyId);
      } else if (connectionLostRef.current) {
        checkWaitingQuestion();
      }
      connectionLostRef.current = false;
      // Behind the request for the replay: if the turn has ended meanwhile, the
      // page hears that first.
      Object.entries(turnsOf(falconStore)).forEach(([chat, turn]) => {
        if (turn.isStopping) ws.send(stopFrame(chat, turn.id));
      });
    };

    const turnHere = () => {
      const turns = turnsOf(falconStore);
      const chat = falconStore.getState().currentConversationId;
      turns[chat] ||= newTurn();
      return turns[chat];
    };

    const receive = (parsed) => {
      try {
        const { type, data, seq } = parsed;
        if (RUN_ENDS.has(type)) {
          if (data?.conversation_id)
            runningRef.current.delete(data.conversation_id);
          else runningRef.current = new Set();
        }
        const ended = LAST_FRAMES.has(type)
          ? turnsOf(falconStore)[data?.conversation_id]
          : null;
        if (ended) endTurn(ended);
        // Whichever chat it was for, the open page may show something old now.
        if (type === "tool_call_result") announceToolDone(data?.tool_name);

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

        // After a break the replay and the live frames overlap.
        if (typeof seq === "number" && seq > 0) {
          const chat =
            data?.conversation_id ||
            falconStore.getState().currentConversationId;
          if (chat) {
            const turn = (turnsOf(falconStore)[chat] ||= newTurn());
            if (turn.isBroken && seq <= turn.last) return;
            turn.last = Math.max(turn.last, seq);
          }
        }

        // Map backend message_id to frontend's placeholder message
        // Frontend creates "assistant-<timestamp>", backend sends "<uuid>"
        if (data?.message_id) {
          const store = falconStore.getState();
          if (
            store.streamingMessageId &&
            store.streamingMessageId !== data.message_id &&
            store.messages?.some((m) => m.id === data.message_id)
          ) {
            // A reply that is on the screen already: the new message got lost
            // with the connection, and the server plays its last run again.
            if (type !== "done" && type !== "error") return;
          } else if (
            store.streamingMessageId &&
            store.streamingMessageId !== data.message_id
          ) {
            // Update the placeholder message ID to match backend
            updateMessage(store.streamingMessageId, { id: data.message_id });
            setStreaming(true, data.message_id);
            // The reply has begun, so the server has the clicked answer.
            store.settleAnswer();
          }
        }

        const hasNoMessage = (id) =>
          falconStore.getState().messages?.every((m) => m.id !== id);

        // The model is heard of again, or nobody waits for it any more.
        if (type !== "model_slow" && data?.message_id) {
          const { messages } = falconStore.getState();
          if (messages?.some((m) => m.id === data.message_id && m.waiting))
            updateMessage(data.message_id, { waiting: null });
        }

        if (REPLY_FRAMES.has(type)) {
          const { isStreaming, streamingMessageId, messages, addMessage } =
            falconStore.getState();
          // This chat was opened while the reply was being written.
          if (data.message_id && isStreaming && !streamingMessageId) {
            const shown = messages?.find((m) => m.id === data.message_id);
            // It was saved in the meantime, and the saved one is complete.
            if (shown && !shown.isUnsaved && !shown.isAsking) return;
            turnHere().isBroken = true;
            if (!shown)
              addMessage({
                id: data.message_id,
                role: "assistant",
                content: "",
                created_at: new Date().toISOString(),
                isUnsaved: true,
              });
            setStreaming(true, data.message_id);
          }
          if (data.message_id && hasNoMessage(data.message_id)) {
            if (unshownRef.current.id !== data.message_id)
              unshownRef.current = { id: data.message_id, frames: [] };
            unshownRef.current.frames.push({ type, data });
          }
          writeReply(type, data);
          return;
        }

        switch (type) {
          case "iteration_start":
            updateMessage(data.message_id, {
              currentIteration: data.iteration,
              maxIterations: data.max_iterations,
            });
            break;

          case "model_slow":
            updateMessage(data.message_id, { waiting: data.message });
            break;

          case "done": {
            // A chat opened again while its reply was being written holds no
            // message for it, so none of its text was shown. The server saves
            // the reply before it sends "done".
            if (
              data?.message_id &&
              data.conversation_id ===
                falconStore.getState().currentConversationId &&
              hasNoMessage(data.message_id)
            )
              turnHere().isBroken = true;
            endRun({ finished: true, messageId: data?.message_id });
            unshownRef.current = { id: null, frames: [] };
            break;
          }

          case "stopped": {
            // Stop was clicked, here or in another tab — clear streaming state
            // so they can send new messages
            const { isStreaming: wasStreaming, streamingMessageId: stoppedId } =
              falconStore.getState();
            // Opened while the reply was being written: the server has saved what
            // there was of it.
            if (wasStreaming && !stoppedId) turnHere().isBroken = true;
            endRun();
            // Once the answer is complete, a Stop only ends the work on its title.
            if (wasStreaming && stoppedId && !data?.finished)
              updateMessage(stoppedId, { stopped: true });
            break;
          }

          case "cancelled": {
            // Agent was cancelled (server-side) — same as stopped
            endRun();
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

            endRun();
            if (isCurrentConversation && hasNoMessage(messageId))
              showUnsavedReply(messageId);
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
            // The answer for a chat that was left again, for a new one perhaps.
            if (
              data.conversation_id &&
              data.conversation_id !==
                falconStore.getState().currentConversationId
            )
              break;
            // Its last frame was faster than this answer, which was made before. Or
            // the next question was: nothing was asked about that turn.
            if (
              turnHere().isOver ||
              (!turnHere().isBroken && isOtherTurn(turnHere(), data))
            )
              break;
            turnHere().isBroken = true;
            if (
              isOtherTurn(turnHere(), data) ||
              (data.turn_id && data.turn_id === turnHere().endedId)
            ) {
              // The server knows only another turn: this one is over, or the
              // question never got there. Its end was not heard, so its name is
              // forgotten: should it still run, the chat can be opened with it.
              // Or the server names the one that has ended here already.
              turnHere().id = isOtherTurn(turnHere(), data)
                ? null
                : data.turn_id;
              endTurn(turnHere());
              endRun();
              break;
            }
            if (data.turn_id) turnHere().id = data.turn_id;
            // The server says next how it ended: stopped, or its worker died.
            if (data.status === "cancelled" && data.conversation_id) break;
            if (data.status === "running") {
              // Stream is still active — replayed events will follow, then live events
              setStreaming(true, falconStore.getState().streamingMessageId);
            } else if (!OVER.has(data.status) || data.event_count === 0) {
              // No active stream: the reply was missed, or its end. "none" can also
              // mean that Redis is away, and then its end still comes.
              if (OVER.has(data.status)) endTurn(turnHere());
              endRun();
            }
            break;

          // All that the server has of a run that is over has come. Its last frame
          // may be missing there.
          case "replay_end":
            if (falconStore.getState().isStreaming) {
              endTurn(turnHere());
              endRun({ finished: true });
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
      } finally {
        sendUnsent();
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
      isAcceptedRef.current = true;
      const turn = turnsOf(falconStore)[parsed?.data?.conversation_id];
      if (turn && isLate(turn, parsed)) return;
      inOrder(parsed).forEach(receive);
    };

    ws.onerror = () => {
      // errors are handled via onclose
    };

    ws.onclose = (event) => {
      clearInterval(pingRef.current);
      if (socketRef.current !== ws) return;
      socketRef.current = null;
      connectionLostRef.current = true;
      isAcceptedRef.current = false;
      runningRef.current = new Set();
      replaysRef.current = {};

      // Refusals - do NOT retry; end any active client stream before returning
      if (FALCON_NO_RETRY_CLOSE_CODES.has(event.code)) {
        if (mountedRef.current) {
          notifyAccountSwitchedClose(event);
        }
        giveUp();
        setStreaming(false);
        return;
      }

      if (!mountedRef.current) return;

      if (event.code === AUTH_REJECTED_CLOSE_CODE) {
        authFailuresRef.current += 1;
        if (authFailuresRef.current >= MAX_AUTH_FAILURES) {
          giveUp();
          return;
        }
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
    sendUnsent,
    updateMessage,
    setStreaming,
    setActiveSkill,
    writeReply,
    showUnsavedReply,
    giveUp,
    loadSaved,
    checkWaitingQuestion,
    endRun,
    inOrder,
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
      isAcceptedRef.current = false;
      runningRef.current = new Set();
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

  // The chat frame for a message as the person sees the chat now.
  const chatPayload = useCallback(
    (message, conversationId, context, fileIds, confirmation) => {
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
        turn_id: newTurnId(),
      };

      if (activeSkill) {
        payload.skill_id = activeSkill.id;
      }
      if (confirmation) {
        payload.confirmation = confirmation;
      } else {
        // A typed "yes" means the question on this screen, empty for none.
        // Another tab may have one open, and that one it must not answer.
        const typed = store.messages?.filter((m) => m.role === "user").pop();
        payload.question_seen = typed?.question_seen ?? "";
      }
      return payload;
    },
    [falconStore],
  );

  const post = useCallback(
    (payload) => {
      const { conversation_id: conversationId } = payload;
      if (
        socketRef.current &&
        socketRef.current.readyState === WebSocket.OPEN
      ) {
        if (conversationId) {
          turnsOf(falconStore)[conversationId] = newTurn({
            id: payload.turn_id,
          });
          delete replaysRef.current[conversationId];
          runningRef.current.add(conversationId);
        }
        socketRef.current.send(JSON.stringify(payload));
        return true;
      }
      return false;
    },
    [falconStore],
  );

  const sendChat = useCallback(
    (message, conversationId, context, fileIds) => {
      const payload = chatPayload(message, conversationId, context, fileIds);
      if (post(payload)) return true;
      if (keepUnsent)
        waitForConnection(
          falconStore.getState().holdMessage(payload, currentWorkspaceId),
        );
      return false;
    },
    [
      chatPayload,
      post,
      keepUnsent,
      waitForConnection,
      falconStore,
      currentWorkspaceId,
    ],
  );

  const sendAgain = useCallback(
    (messageId) => {
      const id = falconStore.getState().retryMessage(messageId);
      if (!id) return;
      waitForConnection(id);
      sendUnsent();
    },
    [falconStore, sendUnsent, waitForConnection],
  );

  // A click on Confirm or Cancel: an ordinary message that also names the
  // question. `confirmation` is {question_id, answer: "confirm" | "cancel"}.
  // It never waits for a connection: by then the question may be another one.
  const sendAnswer = useCallback(
    (confirmation, conversationId, context) => {
      const text = ANSWER_TEXT[confirmation.answer];
      const sent = post(
        chatPayload(text, conversationId, context, [], confirmation),
      );
      if (sent) clickedRef.current = confirmation.question_id;
      return sent;
    },
    [chatPayload, post],
  );

  const sendActivateSkill = useCallback((skillId) => {
    if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
      socketRef.current.send(
        JSON.stringify({ type: "activate_skill", skill_id: skillId }),
      );
    }
  }, []);

  const sendStop = useCallback(() => {
    const {
      currentConversationId: conversationId,
      streamingMessageId,
      unsent,
      failUnsent,
    } = falconStore.getState();
    // Nothing runs yet: the message just does not go out.
    const waiting =
      streamingMessageId &&
      unsent?.find((entry) => entry.replyId === streamingMessageId);
    if (waiting) {
      failUnsent(waiting.message.id);
      return;
    }
    if (streamingMessageId) {
      stoppedMessageIdsRef.current.add(streamingMessageId);
    }
    const turns = turnsOf(falconStore);
    // Something is written here, so it is not the turn that is over.
    if (turns[conversationId]?.isOver)
      turns[conversationId] = newTurn({ isBroken: true });
    const turn = turns[conversationId];
    // Until the turn has ended: this connection may break before the server reads
    // it, and then the next one says it again.
    if (turn) turn.isStopping = true;
    if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
      socketRef.current.send(stopFrame(conversationId, turn?.id));
      return;
    }
    if (turn) {
      updateMessage(streamingMessageId, { waiting: STOP_WAITS });
      connectNow();
      return;
    }
    // Nothing went out, so nothing runs.
    setStreaming(false);
  }, [falconStore, connectNow, setStreaming, updateMessage]);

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

  // For a chat that was just opened: nothing of a running reply is on the
  // screen, so all of it is asked for, also what this tab has seen before.
  const sendReconnect = useCallback(
    (conversationId) => {
      if (!conversationId) return false;
      const turns = turnsOf(falconStore);
      const before = turns[conversationId];
      turns[conversationId] = newTurn({
        isBroken: true,
        endedId: before?.isOver ? before.id : null,
        // A Stop that still waits is for the turn that it names.
        ...(before?.isStopping ? { id: before.id, isStopping: true } : {}),
      });
      unshownRef.current = { id: null, frames: [] };
      if (
        socketRef.current &&
        socketRef.current.readyState === WebSocket.OPEN
      ) {
        socketRef.current.send(
          JSON.stringify({
            type: "reconnect",
            conversation_id: conversationId,
            last_seq: 0,
          }),
        );
        replaysRef.current[conversationId] = newReplay(
          0,
          falconStore.getState().selectionToken,
        );
        return true;
      }
      return false;
    },
    [falconStore],
  );

  return {
    sendChat,
    sendAgain,
    sendAnswer,
    sendStop,
    sendFeedback,
    sendActivateSkill,
    sendReconnect,
  };
};

export default useFalconSocket;
