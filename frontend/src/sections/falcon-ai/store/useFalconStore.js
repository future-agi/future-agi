import { create } from "src/utils/zustand";
import { useShallow } from "zustand/react/shallow";
import {
  readAnswered,
  readQuestion,
  withoutQuestion,
} from "../helpers/confirmation";

let _blockIdCounter = 0;

/**
 * Build an ordered blocks array from legacy content + tool_calls fields.
 * Used when loading historical messages that don't have blocks yet.
 */
function _buildBlocksFromLegacy(msg) {
  const blocks = [];
  // For historical messages, show tool calls first then text (original order)
  if (msg.tool_calls?.length) {
    msg.tool_calls.forEach((tc) => {
      blocks.push({
        type: "tool_call",
        id: tc.call_id || `tc-${blocks.length}`,
        toolCall: tc,
      });
    });
  }
  if (msg.content) {
    blocks.push({ type: "text", id: "text-main", content: msg.content });
  }
  if (msg.completion_card) {
    blocks.push({
      type: "completion_card",
      id: "completion",
      card: msg.completion_card,
    });
  }
  return blocks;
}

/**
 * Put a question into the reply that asks it. `status` is "open", "sending"
 * while a click is on its way, or "closed"; `answer` is the button that was
 * clicked, or null.
 */
function _askIn(message, question) {
  const blocks = (message.blocks || []).filter(
    (b) => b.type !== "confirmation",
  );
  const at = blocks.map((b) => b.type).lastIndexOf("text");
  const rest = at < 0 ? null : withoutQuestion(blocks[at].content, question);
  if (rest !== null) blocks[at] = { ...blocks[at], content: rest };
  return {
    ...message,
    confirmation: { status: "open", answer: null, ...question },
    blocks: [
      ...blocks.filter((b) => b.type !== "text" || b.content),
      { type: "confirmation", id: `confirmation-${question.question_id}` },
    ],
  };
}

/**
 * The saved messages with those that only this page has: a question that never
 * reached the server, the reply it stopped in, or is still writing in a chat that
 * was just opened. Each stays behind the questions that it stands behind here; the
 * last one stays the last, the history may come after its first words.
 */
function _withUnsaved({ messages, streamingMessageId }, saved) {
  const isAsked = (m) => m.role === "user" && !m.isUnsaved && !m.delivery;
  const result = [...saved];
  messages.forEach((m, i) => {
    if (!m.isUnsaved || m.delivery || saved.some(({ id }) => id === m.id))
      return;
    const later = messages
      .slice(i + 1)
      .some((other) => !other.delivery && other.id !== streamingMessageId);
    const before = messages.slice(0, i).filter(isAsked).length;
    const next = result.filter(isAsked)[before];
    const at = later && next ? result.indexOf(next) : result.length;
    result.splice(at, 0, m);
  });
  return result;
}

/** What stood there already, in the order in which it was written. */
function _blocksShown(shown, saved) {
  const steps = (m) =>
    (m.tool_calls || []).map((tc) => `${tc.call_id} ${tc.status}`).join();
  const isSame =
    shown?.blocks?.length &&
    !shown.confirmation &&
    shown.content === saved.content &&
    steps(shown) === steps(saved) &&
    Boolean(shown.completion_card) === Boolean(saved.completion_card);
  return isSame ? shown.blocks : null;
}

const _unsentIn = ({ unsent }, conversationId) =>
  unsent
    .filter((entry) => entry.payload.conversation_id === conversationId)
    .map((entry) => entry.message);

const _emptyReply = (id) => ({
  id,
  role: "assistant",
  content: "",
  created_at: new Date().toISOString(),
  blocks: [],
});

/** Put the chat's open question into its saved messages. */
function _askInHistory(messages, question) {
  if (!question) return messages;
  const at = messages
    .map((m) =>
      question.message_id
        ? m.id === question.message_id
        : m.role === "assistant" &&
          withoutQuestion(m.content, question) !== null,
    )
    .lastIndexOf(true);
  // The reply itself was not saved: the question must be seen all the same.
  if (at < 0)
    return [
      ...messages,
      _askIn(
        {
          id: question.message_id || `question-${question.question_id}`,
          role: "assistant",
          content: "",
          // Its text may still come.
          isAsking: true,
        },
        question,
      ),
    ];
  return messages.map((m, i) => (i === at ? _askIn(m, question) : m));
}

/** Change the questions `change` returns something for, and nothing else. */
function _mapQuestions(messages, change) {
  let changed = false;
  const next = messages.map((m) => {
    const update = m.confirmation && change(m.confirmation);
    if (!update) return m;
    changed = true;
    return { ...m, confirmation: { ...m.confirmation, ...update } };
  });
  return changed ? next : messages;
}

const _close = (messages, statuses) =>
  _mapQuestions(
    messages,
    ({ status }) => statuses.includes(status) && { status: "closed" },
  );

/** The clicked answer did not arrive: give the buttons back. */
const _reopen = (messages) =>
  _mapQuestions(
    messages,
    ({ status }) => status === "sending" && { status: "open", answer: null },
  );

export function createFalconStore() {
  return create((set, get) => ({
  // Sidebar state
  isSidebarOpen: false,
  openSidebar: () => set({ isSidebarOpen: true }),
  closeSidebar: () => set({ isSidebarOpen: false }),
  toggleSidebar: () => set((s) => ({ isSidebarOpen: !s.isSidebarOpen })),

  // Context selector
  selectedContext: "auto",
  setSelectedContext: (ctx) => set({ selectedContext: ctx }),

  // Skills
  skills: [],
  activeSkill: null,
  setSkills: (skills) => set({ skills }),
  setActiveSkill: (skill) => set({ activeSkill: skill }),
  clearActiveSkill: () => set({ activeSkill: null }),

  // Attached files for current message
  attachedFiles: [], // [{id, name, size, content_type, url}]
  addAttachedFile: (file) =>
    set((s) => ({ attachedFiles: [...s.attachedFiles, file] })),
  removeAttachedFile: (id) =>
    set((s) => ({
      attachedFiles: s.attachedFiles.filter((f) => f.id !== id),
    })),
  clearAttachedFiles: () => set({ attachedFiles: [] }),

  // Connectors (cached for display in context selector)
  connectors: [],
  setConnectors: (connectors) => set({ connectors }),

  // Skills menu trigger (for slash command /skills)
  skillsMenuTrigger: 0,
  triggerSkillsMenu: () =>
    set((s) => ({ skillsMenuTrigger: s.skillsMenuTrigger + 1 })),

  // Customize panel
  showCustomize: false,
  setShowCustomize: (show) => set({ showCustomize: show }),

  // Pending prefill — set by callers (e.g. "Fix with Falcon" buttons) that open
  // the sidebar with a pre-composed message. ChatInput hydrates its text from
  // this on mount and clears it. Skills are activated via inline /<slug>
  // syntax within the prompt itself, so no separate skill field is needed.
  pendingPrompt: null,
  setPendingPrompt: (prompt) => set({ pendingPrompt: prompt }),
  clearPendingPrompt: () => set({ pendingPrompt: null }),

  // Epochs invalidate in-flight work even when the same ID is selected again.
  resetGeneration: 0,
  conversationGeneration: 0,
  // Shared HTTP-create/socket submission; recovery requires its matching ID.
  pendingDraft: null,

  // Chat state
  conversations: [],
  currentConversationId: null,
  selectionToken: null,
  messages: [],
  isStreaming: false,
  streamingMessageId: null,
  // Typed messages that have not gone out, oldest first:
  // {message, replyId, payload, workspaceId}. `message.delivery` is "sending"
  // while they wait for the connection, or "failed".
  unsent: [],
  // What is known of the running turn of each chat (helpers/turns.js). The sockets
  // write into it; nothing is drawn from it.
  turns: {},

  // Conversation actions
  setConversations: (conversations) => set({ conversations }),
  setCurrentConversation: (id) => {
    // Each opening owns its responses, even when the same chat is reopened.
    const selectionToken = Symbol();
    set((s) => ({
      currentConversationId: id,
      selectionToken,
      messages: _unsentIn(s, id),
      // A reply still being written belongs to the chat being left: its frames
      // are dropped here, and Stop would point at its message. The picker
      // restores this from the opened chat's own stream status.
      isStreaming: false,
      streamingMessageId: null,
      conversationGeneration: s.conversationGeneration + 1,
    }));
    return () => get().selectionToken === selectionToken;
  },

  // Message actions
  // `openConfirmation`: the chat's open question as the server sends it.
  setMessages: (messages, openConfirmation = null) =>
    set((s) => ({
      messages: _askInHistory(
        [
          ..._withUnsaved(s, messages),
          ..._unsentIn(s, s.currentConversationId),
          // The empty reply below a message that still waits.
          ...s.messages.filter(
            (m) =>
              m.id === s.streamingMessageId &&
              s.unsent.some((entry) => entry.replyId === m.id),
          ),
        ].map((m) => {
          const message = {
            ...m,
            blocks: m.blocks?.length
              ? m.blocks
              : _blocksShown(
                  s.messages.find(({ id }) => id === m.id),
                  m,
                ) || _buildBlocksFromLegacy(m),
          };
          const answered = readAnswered(m);
          return answered ? _askIn(message, answered) : message;
        }),
        readQuestion(openConfirmation),
      ),
    })),
  addMessage: (message) =>
    set((s) => {
      const added = { ...message, blocks: message.blocks || [] };
      if (message.role !== "user") return { messages: [...s.messages, added] };
      // Whatever the person writes next answers the open question. The message
      // keeps which one they saw; the socket hook sends it along.
      const seen = s.messages.find((m) => m.confirmation?.status === "open");
      if (seen) added.question_seen = seen.confirmation.question_id;
      return { messages: [..._close(s.messages, ["open"]), added] };
    }),
  updateMessage: (id, updates) =>
    set((s) => ({
      messages: s.messages.map((m) => {
        if (m.id !== id) return m;
        const updated = { ...m, ...updates };
        // If a completion_card was just set, add it as a block
        if (updates.completion_card && updated.blocks?.length) {
          // Only add if not already present
          const hasCompletionBlock = updated.blocks.some(
            (b) => b.type === "completion_card",
          );
          if (!hasCompletionBlock) {
            updated.blocks = [
              ...updated.blocks,
              {
                type: "completion_card",
                id: "completion",
                card: updates.completion_card,
              },
            ];
          }
        }
        // If blocks not set, build from content + tool_calls (backward compat)
        if (
          !updated.blocks &&
          (updated.content || updated.tool_calls?.length)
        ) {
          updated.blocks = _buildBlocksFromLegacy(updated);
        }
        return updated;
      }),
    })),
  appendTextDelta: (messageId, delta) =>
    set((s) => ({
      messages: s.messages.map((m) => {
        if (m.id !== messageId) return m;
        const blocks = m.blocks || [];
        const lastBlock = blocks[blocks.length - 1];
        // If last block is text, append to it
        if (lastBlock && lastBlock.type === "text") {
          return {
            ...m,
            content: (m.content || "") + delta,
            blocks: [
              ...blocks.slice(0, -1),
              { ...lastBlock, content: lastBlock.content + delta },
            ],
          };
        }
        // Otherwise create new text block
        return {
          ...m,
          content: (m.content || "") + delta,
          blocks: [
            ...blocks,
            { type: "text", id: `text-${++_blockIdCounter}`, content: delta },
          ],
        };
      }),
    })),

  // The model began its answer anew: `content` is what stays of the reply. Only
  // the last block can be text of the broken start.
  takeBackText: (messageId, content) =>
    set((s) => ({
      messages: s.messages.map((m) => {
        if (m.id !== messageId) return m;
        const extra = (m.content || "").length - content.length;
        const blocks = m.blocks || [];
        const last = blocks[blocks.length - 1];
        if (extra <= 0 || last?.type !== "text") return m;
        const rest = last.content.slice(0, -extra);
        return {
          ...m,
          content,
          blocks: [
            ...blocks.slice(0, -1),
            ...(rest ? [{ ...last, content: rest }] : []),
          ],
        };
      }),
    })),

  // Unsent message actions
  // The message just typed waits for the connection.
  holdMessage: (payload, workspaceId) => {
    const { messages, streamingMessageId } = get();
    const typed = messages.filter((m) => m.role === "user").pop();
    const message = { ...typed, delivery: "sending" };
    set((s) => ({
      unsent: [
        ...s.unsent,
        { message, replyId: streamingMessageId, payload, workspaceId },
      ],
      messages: s.messages.map((m) => (m.id === typed.id ? message : m)),
    }));
    return message.id;
  },
  // It goes out now. Taken off the list first, so it can go out only once.
  releaseMessage: (id) =>
    set((s) => {
      const entry = s.unsent.find((e) => e.message.id === id);
      const unsent = s.unsent.filter((e) => e !== entry);
      if (entry?.payload.conversation_id !== s.currentConversationId)
        return { unsent };
      const messages = s.messages.map((m) =>
        m.id === id ? { ...m, delivery: undefined } : m,
      );
      return {
        unsent,
        messages: messages.some((m) => m.id === entry.replyId)
          ? messages
          : [...messages, _emptyReply(entry.replyId)],
        isStreaming: true,
        streamingMessageId: entry.replyId,
      };
    }),
  // One message, or all that wait, cannot go out: the person sends it again.
  failUnsent: (id = null) =>
    set((s) => {
      const failing = s.unsent.filter(
        ({ message }) =>
          message.delivery === "sending" && (!id || message.id === id),
      );
      if (!failing.length) return s;
      const failed = new Map(
        failing.map(({ message }) => [
          message.id,
          { ...message, delivery: "failed" },
        ]),
      );
      const replies = failing.map((entry) => entry.replyId);
      const seen = failing.map((entry) => entry.payload.question_seen);
      return {
        unsent: s.unsent.map((entry) => ({
          ...entry,
          message: failed.get(entry.message.id) || entry.message,
        })),
        // The question it was to answer has no answer yet.
        messages: _mapQuestions(
          s.messages
            .filter((m) => !replies.includes(m.id))
            .map((m) => failed.get(m.id) || m),
          (q) =>
            q.status === "closed" &&
            !q.answer &&
            !q.note &&
            seen.includes(q.question_id) && { status: "open" },
        ),
        ...(replies.includes(s.streamingMessageId)
          ? { isStreaming: false, streamingMessageId: null }
          : {}),
      };
    }),
  // "Send again": the message waits anew, as the last one of the chat.
  retryMessage: (id) => {
    const { unsent, isStreaming } = get();
    const entry = unsent.find(
      ({ message }) => message.id === id && message.delivery === "failed",
    );
    if (!entry || isStreaming) return null;
    const now = Date.now();
    const replyId = `assistant-${now}`;
    const message = {
      ...entry.message,
      id: `user-${now}`,
      created_at: new Date(now).toISOString(),
      delivery: "sending",
    };
    set((s) => ({
      unsent: [
        ...s.unsent.filter((e) => e !== entry),
        { ...entry, message, replyId },
      ],
      messages: [
        ..._close(
          s.messages.filter((m) => m.id !== id),
          ["open"],
        ),
        message,
        _emptyReply(replyId),
      ],
      isStreaming: true,
      streamingMessageId: replyId,
    }));
    return message.id;
  },

  // Question actions (the question is stored on the message that asks it)
  askQuestion: (data) =>
    set((s) => {
      const question = readQuestion(data);
      const id = question?.message_id || s.streamingMessageId;
      const asking = question && s.messages.find((m) => m.id === id);
      if (!asking) return s;
      // The same frame can come twice. An answer given meanwhile stays.
      const isRepeat =
        asking.confirmation?.question_id === question.question_id;
      const asked = {
        ..._askIn(asking, question),
        ...(isRepeat ? { confirmation: asking.confirmation } : {}),
      };
      return {
        // The newest question replaces any other.
        messages: (isRepeat
          ? s.messages
          : _close(s.messages, ["open", "sending"])
        ).map((m) => (m.id === id ? asked : m)),
      };
    }),
  // A click counts once: false when the question no longer waits for one.
  takeAnswer: (questionId, answer) => {
    const { messages, isStreaming } = get();
    if (isStreaming) return false;
    const next = _mapQuestions(
      messages,
      (q) =>
        q.question_id === questionId &&
        q.status === "open" && { status: "sending", answer },
    );
    set({ messages: next });
    return next !== messages;
  },
  // The server works on the clicked answer.
  settleAnswer: () =>
    set((s) => ({ messages: _close(s.messages, ["sending"]) })),
  // How the clicked question ended. The chat may have been loaded anew since,
  // so the card is given back to the message that asked.
  endClick: (messageId, question, outcome) =>
    set((s) => ({
      messages: s.messages.map((m) =>
        m.id === messageId
          ? _askIn(m, { ...question, status: "closed", ...outcome })
          : m,
      ),
    })),
  // The server's word on which question is open. An answer from another tab
  // closes the one here.
  syncQuestion: (openConfirmation) =>
    set((s) => {
      const openId = readQuestion(openConfirmation)?.question_id;
      return {
        messages: _mapQuestions(s.messages, (q) =>
          q.question_id === openId
            ? { status: "open", answer: null }
            : q.status !== "closed" && { status: "closed", answer: null },
        ),
      };
    }),

  // Tool call actions (stored on the message object)
  addToolCall: (messageId, toolCall) =>
    set((s) => ({
      messages: s.messages.map((m) =>
        m.id === messageId
          ? {
              ...m,
              tool_calls: [...(m.tool_calls || []), toolCall],
              blocks: [
                ...(m.blocks || []),
                { type: "tool_call", id: toolCall.call_id, toolCall },
              ],
            }
          : m,
      ),
    })),
  updateToolCall: (messageId, callId, updates) =>
    set((s) => ({
      messages: s.messages.map((m) =>
        m.id === messageId
          ? {
              ...m,
              tool_calls: (m.tool_calls || []).map((tc) =>
                tc.call_id === callId ? { ...tc, ...updates } : tc,
              ),
              blocks: (m.blocks || []).map((b) =>
                b.type === "tool_call" && b.id === callId
                  ? { ...b, toolCall: { ...b.toolCall, ...updates } }
                  : b,
              ),
            }
          : m,
      ),
    })),

  // Streaming
  setStreaming: (isStreaming, messageId = null) =>
    set((s) => ({
      isStreaming,
      streamingMessageId: messageId,
      // Without a run no click is on its way, so no button may wait for it.
      messages: isStreaming ? s.messages : _reopen(s.messages),
    })),

  // Navigation (from agent navigate events)
  pendingNavigation: null,
  setPendingNavigation: (path) => set({ pendingNavigation: path }),
  clearPendingNavigation: () => set({ pendingNavigation: null }),

  // Reset
  resetChat: () =>
    set((s) => ({
      conversationGeneration: s.conversationGeneration + 1,
      messages: [],
      isStreaming: false,
      streamingMessageId: null,
      attachedFiles: [],
    })),
  resetAll: ({ draft = null } = {}) =>
    set((s) => ({
      resetGeneration: s.resetGeneration + 1,
      conversationGeneration: s.conversationGeneration + 1,
      pendingDraft: null,
      isSidebarOpen: false,
      conversations: [],
      currentConversationId: null,
      selectionToken: null,
      messages: [],
      unsent: [],
      turns: {},
      isStreaming: false,
      streamingMessageId: null,
      selectedContext: "auto",
      activeSkill: null,
      skills: [],
      connectors: [],
      attachedFiles: draft?.files || [],
      pendingNavigation: null,
      showCustomize: false,
      pendingPrompt: draft?.text || null,
    })),
  }));
}

const useFalconStore = createFalconStore();

export default useFalconStore;
export const useShallowFalcon = (fn) => useFalconStore(useShallow(fn));
