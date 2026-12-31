import { describe, it, expect, beforeEach, vi, afterEach } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

let lastWsInstance = null;

class MockWebSocket {
  static OPEN = 1;

  constructor(url) {
    this.url = url;
    this.readyState = 1; // OPEN
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.onclose = null;
    this.send = vi.fn();
    this.close = vi.fn();
    lastWsInstance = this;
  }
}

globalThis.WebSocket = MockWebSocket;
const flushTicket = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { accessToken: "mock-token" } }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "mock-ws" }),
}));

vi.mock("src/config-global", () => ({
  HOST_API: "http://localhost:8000",
  CURRENT_ENVIRONMENT: "local",
}));

const { getConversation } = vi.hoisted(() => ({ getConversation: vi.fn() }));
vi.mock("../hooks/useFalconAPI", () => ({ getConversation }));

describe("useFalconSocket event routing", () => {
  let useFalconStore;
  let useFalconSocket;

  beforeEach(async () => {
    lastWsInstance = null;
    let ticketSeq = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        ticketSeq += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ticket: `t${String(ticketSeq).padStart(42, "0")}`,
          }),
        };
      }),
    );
    // The signed-in tab knows its account, so its socket opens at once.
    sessionStorage.setItem(SS_KEY_USER_ID, "mock-user");
    const storeMod = await import("../store/useFalconStore");
    useFalconStore = storeMod.default;
    useFalconStore.getState().resetAll();

    const socketMod = await import("../hooks/useFalconSocket");
    useFalconSocket = socketMod.useFalconSocket;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  // The socket hands widget updates to the Imagine tab that asked (see the
  // callback tests below); the tab merges each one with mergeWidgetUpdate.
  it("renames a bound half-width chart without changing its other fields", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-lat",
      type: "bar_chart",
      title: "Latency",
      config: { categories: ["duration"] },
      dataBinding: { seriesFromSpans: { valuePath: "latency_ms" } },
      position: { row: 1, col: 6, colSpan: 6, rowSpan: 1 },
    };

    expect(
      mergeWidgetUpdate(chart, {
        id: chart.id,
        type: chart.type,
        title: "P95 latency",
      }),
    ).toEqual({ ...chart, title: "P95 latency" });
  });

  it("moves a half-width chart without changing its row or spans", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-lat",
      type: "bar_chart",
      title: "Latency",
      position: { row: 1, col: 0, colSpan: 6, rowSpan: 2 },
    };

    expect(
      mergeWidgetUpdate(chart, {
        id: chart.id,
        type: chart.type,
        position: { col: 6 },
      }),
    ).toEqual({
      ...chart,
      position: { row: 1, col: 6, colSpan: 6, rowSpan: 2 },
    });
  });

  it("moves a chart with no stored position inside the grid with default spans", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-lat",
      type: "bar_chart",
      title: "Latency",
      position: null,
    };

    expect(
      mergeWidgetUpdate(chart, {
        id: chart.id,
        type: chart.type,
        position: { col: 6 },
      }),
    ).toEqual({
      ...chart,
      position: { row: 0, col: 6, colSpan: 6, rowSpan: 1 },
    });
  });

  it("keeps the position when an update omits it and clears it when sent as null", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-lat",
      type: "bar_chart",
      title: "Latency",
      position: { row: 1, col: 6, colSpan: 6, rowSpan: 2 },
    };

    const renamed = mergeWidgetUpdate(chart, {
      id: chart.id,
      type: chart.type,
      title: "P95 latency",
    });
    expect(renamed).toEqual({ ...chart, title: "P95 latency" });

    expect(
      mergeWidgetUpdate(renamed, {
        id: chart.id,
        type: chart.type,
        position: null,
      }),
    ).toEqual({ ...chart, title: "P95 latency", position: null });
  });

  it("resizes a half-width chart without changing its row or column", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-lat",
      type: "bar_chart",
      title: "Latency",
      position: { row: 1, col: 0, colSpan: 6, rowSpan: 2 },
    };

    expect(
      mergeWidgetUpdate(chart, {
        id: chart.id,
        type: chart.type,
        position: { colSpan: 12 },
      }),
    ).toEqual({
      ...chart,
      position: { row: 1, col: 0, colSpan: 12, rowSpan: 2 },
    });
  });

  it("places a chart at every key of a full new position", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-lat",
      type: "bar_chart",
      title: "Latency",
      position: { row: 1, col: 0, colSpan: 6, rowSpan: 2 },
    };
    const placed = { row: 3, col: 4, colSpan: 8, rowSpan: 1 };

    expect(
      mergeWidgetUpdate(chart, {
        id: chart.id,
        type: chart.type,
        position: placed,
      }),
    ).toEqual({ ...chart, position: placed });
  });

  it("keeps a chart with no stored position unplaced when it is renamed", async () => {
    const { mergeWidgetUpdate } = await import(
      "src/components/imagine/useImagineStore"
    );
    const chart = {
      id: "w-all",
      type: "table",
      title: "All spans",
      position: null,
    };

    expect(
      mergeWidgetUpdate(chart, {
        id: chart.id,
        type: chart.type,
        title: "Every span",
      }),
    ).toEqual({ ...chart, title: "Every span" });
  });

  it("surfaces stream errors on active streamingMessageId when message_id is omitted by backend", async () => {
    const convId = "conv-123";
    const placeholderId = "assistant-temp-456";

    useFalconStore.setState({
      currentConversationId: convId,
      messages: [{ id: placeholderId, role: "assistant", content: "" }],
      isStreaming: true,
      streamingMessageId: placeholderId,
    });

    renderHook(() => useFalconSocket());
    await flushTicket();

    expect(lastWsInstance).not.toBeNull();

    // Backend sends an error frame with conversation_id and error, but without message_id
    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "error",
        data: {
          conversation_id: convId,
          error: "Usage limit exceeded",
        },
      }),
    });

    const state = useFalconStore.getState();
    expect(state.isStreaming).toBe(false);
    expect(state.messages[0].error).toBe("Usage limit exceeded");
  });

  it("keeps the partial text and flags a reply that could not be completed", async () => {
    const error =
      "The response could not be completed. Any text shown is partial. Please retry.";
    useFalconStore.setState({
      currentConversationId: "current",
      messages: [{ id: "placeholder", role: "assistant", content: "" }],
      isStreaming: true,
      streamingMessageId: "placeholder",
    });
    renderHook(() => useFalconSocket());
    await flushTicket();

    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "text_delta",
        data: {
          conversation_id: "current",
          message_id: "server-message",
          delta: "I found",
        },
      }),
    });
    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "error",
        data: { conversation_id: "current", error },
      }),
    });

    const state = useFalconStore.getState();
    expect(state.isStreaming).toBe(false);
    expect(state.streamingMessageId).toBeNull();
    expect(state.messages).toHaveLength(1);
    expect(state.messages[0]).toMatchObject({
      id: "server-message",
      content: "I found",
      blocks: [{ type: "text", content: "I found" }],
      error,
    });
  });

  it.each([undefined, "server-message"])(
    "shows the backend model message with message_id=%s",
    async (messageId) => {
      useFalconStore.setState({
        currentConversationId: "current",
        messages: [{ id: "placeholder", role: "assistant", content: "" }],
        isStreaming: true,
        streamingMessageId: "placeholder",
      });
      renderHook(() => useFalconSocket());
      await flushTicket();

      lastWsInstance.onmessage({
        data: JSON.stringify({
          type: "error",
          data: {
            conversation_id: "current",
            message_id: messageId,
            message: "The selected model is temporarily unavailable.",
          },
        }),
      });

      const state = useFalconStore.getState();
      expect(state.messages[0]).toMatchObject({
        id: messageId || "placeholder",
        error: "The selected model is temporarily unavailable.",
      });
      expect(state.isStreaming).toBe(false);
      expect(state.streamingMessageId).toBeNull();
    },
  );

  it.each([undefined, null])(
    "does not fall back to the active reply without a conversation (%s)",
    async (conversationId) => {
      useFalconStore.setState({
        currentConversationId: "current",
        messages: [
          { id: "placeholder", role: "assistant", content: "Partial" },
        ],
        isStreaming: true,
        streamingMessageId: "placeholder",
      });
      renderHook(() => useFalconSocket());
      await flushTicket();
      lastWsInstance.onmessage({
        data: JSON.stringify({
          type: "error",
          data: { conversation_id: conversationId, error: "Unscoped failure" },
        }),
      });
      const state = useFalconStore.getState();
      expect(state.isStreaming).toBe(true);
      expect(state.streamingMessageId).toBe("placeholder");
      expect(state.messages[0]).toEqual({
        id: "placeholder",
        role: "assistant",
        content: "Partial",
      });
    },
  );

  it("does not claim a late error when no conversation is selected", async () => {
    useFalconStore.setState({
      currentConversationId: null,
      messages: [{ id: "placeholder", role: "assistant", content: "" }],
      isStreaming: true,
      streamingMessageId: "placeholder",
    });
    renderHook(() => useFalconSocket());
    await flushTicket();
    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "error",
        data: { conversation_id: "previous", error: "Late failure" },
      }),
    });
    expect(useFalconStore.getState().isStreaming).toBe(true);
    expect(useFalconStore.getState().messages[0].error).toBeUndefined();
  });

  it("ignores the old conversation after a switch, then handles the current error", async () => {
    useFalconStore.setState({ currentConversationId: "previous" });
    renderHook(() => useFalconSocket());
    await flushTicket();
    useFalconStore.setState({
      currentConversationId: "current",
      messages: [{ id: "current-placeholder", role: "assistant", content: "" }],
      isStreaming: true,
      streamingMessageId: "current-placeholder",
    });
    for (const messageId of [undefined, "previous-message"]) {
      lastWsInstance.onmessage({
        data: JSON.stringify({
          type: "error",
          data: {
            conversation_id: "previous",
            message_id: messageId,
            error: "Late failure",
          },
        }),
      });
    }
    expect(useFalconStore.getState().isStreaming).toBe(true);
    expect(useFalconStore.getState().streamingMessageId).toBe(
      "current-placeholder",
    );
    expect(useFalconStore.getState().messages[0]).toEqual({
      id: "current-placeholder",
      role: "assistant",
      content: "",
    });

    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "error",
        data: { conversation_id: "current", message: "Current model failure" },
      }),
    });
    expect(useFalconStore.getState().messages[0].error).toBe(
      "Current model failure",
    );
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });

  it("keeps the generic fallback when a scoped error has no text", async () => {
    useFalconStore.setState({
      currentConversationId: "current",
      messages: [{ id: "placeholder", role: "assistant", content: "" }],
      isStreaming: true,
      streamingMessageId: "placeholder",
    });
    renderHook(() => useFalconSocket());
    await flushTicket();
    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "error",
        data: { conversation_id: "current" },
      }),
    });
    expect(useFalconStore.getState().messages[0].error).toBe(
      "An error occurred",
    );
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });

  it("hands Imagine widget events to the socket's own callback only", async () => {
    useFalconStore.setState({ currentConversationId: "conv-1" });
    const onWidgetRender = vi.fn();
    const view = renderHook(() => useFalconSocket({ onWidgetRender }));
    await flushTicket();
    const event = {
      type: "widget_render",
      data: {
        conversation_id: "conv-1",
        message_id: "m-1",
        action: "add",
        widget: { id: "summary", type: "markdown" },
      },
    };

    lastWsInstance.onmessage({ data: JSON.stringify(event) });
    expect(onWidgetRender).toHaveBeenCalledTimes(1);
    expect(onWidgetRender).toHaveBeenCalledWith(event.data);

    // A socket without the callback (the Falcon sidebar) leaves them alone.
    renderHook(() => useFalconSocket());
    await flushTicket();
    expect(() =>
      lastWsInstance.onmessage({ data: JSON.stringify(event) }),
    ).not.toThrow();
    expect(onWidgetRender).toHaveBeenCalledTimes(1);

    view.unmount();
  });

  it("drops Imagine widget events that arrive after its chat unmounted", async () => {
    useFalconStore.setState({ currentConversationId: "conv-1" });
    const onWidgetRender = vi.fn();
    const view = renderHook(() => useFalconSocket({ onWidgetRender }));
    await flushTicket();
    const socket = lastWsInstance;

    view.unmount();
    socket.onmessage({
      data: JSON.stringify({
        type: "widget_render",
        data: {
          conversation_id: "conv-1",
          action: "add",
          widget: { id: "summary", type: "markdown" },
        },
      }),
    });

    expect(onWidgetRender).not.toHaveBeenCalled();
  });

  it("surfaces stream errors when message_id is explicitly provided", async () => {
    const convId = "conv-123";
    const explicitMsgId = "msg-789";

    useFalconStore.setState({
      currentConversationId: convId,
      messages: [{ id: explicitMsgId, role: "assistant", content: "" }],
      isStreaming: true,
      streamingMessageId: explicitMsgId,
    });

    renderHook(() => useFalconSocket());
    await flushTicket();

    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "error",
        data: {
          conversation_id: convId,
          message_id: explicitMsgId,
          error: "Agent error occurred",
        },
      }),
    });

    const state = useFalconStore.getState();
    expect(state.isStreaming).toBe(false);
    expect(state.messages[0].error).toBe("Agent error occurred");
  });

  // The "done" frame as consumers._run_agent sends it.
  const doneFrame = (conversationId, messageId) => ({
    data: JSON.stringify({
      type: "done",
      seq: 9,
      data: {
        message_id: messageId,
        model_used: "m",
        mode: "",
        input_tokens: 1,
        output_tokens: 1,
        conversation_id: conversationId,
      },
    }),
  });

  it("shows a finished reply in a chat that was opened again while it was written", async () => {
    getConversation.mockResolvedValue({
      status: true,
      result: {
        id: "conv-again",
        messages: [
          { id: "u1", role: "user", content: "Why?" },
          { id: "a1", role: "assistant", content: "Because.", tool_calls: [] },
        ],
      },
    });
    renderHook(() => useFalconSocket());
    await flushTicket();
    // What the chat list leaves behind: the question, and a locked box that
    // belongs to no message.
    useFalconStore.getState().setCurrentConversation("conv-again");
    useFalconStore
      .getState()
      .setMessages([{ id: "u1", role: "user", content: "Why?" }]);
    useFalconStore.getState().setStreaming(true, null);

    lastWsInstance.onmessage(doneFrame("conv-again", "a1"));
    await flushTicket();

    const { isStreaming, messages } = useFalconStore.getState();
    expect(isStreaming).toBe(false);
    expect(messages.map((m) => m.content)).toEqual(["Why?", "Because."]);
    expect(messages[1].blocks).toEqual([
      { type: "text", id: "text-main", content: "Because." },
    ]);
  });

  it("does not load the chat again when its reply is on the page", async () => {
    renderHook(() => useFalconSocket());
    await flushTicket();
    useFalconStore.getState().setCurrentConversation("conv-here");
    useFalconStore
      .getState()
      .setMessages([{ id: "assistant-1", role: "assistant", content: "Hi" }]);
    useFalconStore.getState().setStreaming(true, "assistant-1");

    lastWsInstance.onmessage(doneFrame("conv-here", "a2"));
    await flushTicket();

    expect(getConversation).not.toHaveBeenCalled();
    expect(useFalconStore.getState().messages[0].id).toBe("a2");
  });

  it("leaves the newly opened chat alone when the old chat's reload arrives late", async () => {
    let answer;
    getConversation.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderHook(() => useFalconSocket());
    await flushTicket();
    useFalconStore.getState().setCurrentConversation("conv-a");
    useFalconStore.getState().setStreaming(true, null);
    lastWsInstance.onmessage(doneFrame("conv-a", "a1"));

    useFalconStore.getState().setCurrentConversation("conv-b");
    answer({ result: { messages: [{ id: "a1", role: "assistant" }] } });
    await flushTicket();

    expect(useFalconStore.getState().messages).toEqual([]);
  });

  it("sends an empty vote, never null, when a thumb is taken back", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flushTicket();
    lastWsInstance.send.mockClear();

    result.current.sendFeedback("a1", "up");
    result.current.sendFeedback("a1", null);

    expect(lastWsInstance.send.mock.calls.map(([p]) => JSON.parse(p))).toEqual([
      { type: "feedback", message_id: "a1", feedback: "up" },
      { type: "feedback", message_id: "a1", feedback: "" },
    ]);
  });
});

describe("useFalconSocket attachment notices", () => {
  let useFalconStore;
  let useFalconSocket;

  const olderUser = {
    id: "user-1",
    role: "user",
    content: "earlier",
    files: [{ id: "img-old", name: "old.png" }],
  };
  const newestUser = {
    id: "user-2",
    role: "user",
    content: "what is in these?",
    files: [
      { id: "img-a", name: "a.png" },
      { id: "img-b", name: "b.png" },
      { id: "img-c", name: "c.png" },
    ],
  };
  const placeholder = { id: "assistant-2", role: "assistant", content: "" };

  beforeEach(async () => {
    lastWsInstance = null;
    let ticketSeq = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        ticketSeq += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ticket: `t${String(ticketSeq).padStart(42, "0")}`,
          }),
        };
      }),
    );
    sessionStorage.setItem(SS_KEY_USER_ID, "mock-user");
    const storeMod = await import("../store/useFalconStore");
    useFalconStore = storeMod.default;
    useFalconStore.getState().resetAll();

    const socketMod = await import("../hooks/useFalconSocket");
    useFalconSocket = socketMod.useFalconSocket;

    useFalconStore.setState({
      currentConversationId: "current",
      messages: [olderUser, newestUser, placeholder],
      isStreaming: true,
      streamingMessageId: "assistant-2",
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  const sendNotices = (conversationId, files) =>
    lastWsInstance.onmessage({
      data: JSON.stringify({
        type: "file_notices",
        data: { conversation_id: conversationId, files },
      }),
    });

  it("flags the files of the message just sent in the same turn", async () => {
    renderHook(() => useFalconSocket());
    await flushTicket();

    sendNotices("current", {
      "img-a": { load_error: true },
      "img-c": { skipped: true },
    });

    const state = useFalconStore.getState();
    const sent = state.messages.find((m) => m.id === "user-2");
    expect(sent.files).toEqual([
      { id: "img-a", name: "a.png", load_error: true },
      { id: "img-b", name: "b.png" },
      { id: "img-c", name: "c.png", skipped: true },
    ]);
    // Other messages and the streaming reply are left as they were.
    expect(state.messages.find((m) => m.id === "user-1").files).toEqual(
      olderUser.files,
    );
    expect(state.messages.find((m) => m.id === "assistant-2")).toBeDefined();
    expect(state.streamingMessageId).toBe("assistant-2");
    expect(state.isStreaming).toBe(true);
  });

  it("ignores notices for another conversation", async () => {
    renderHook(() => useFalconSocket());
    await flushTicket();

    sendNotices("other", { "img-a": { load_error: true } });

    const sent = useFalconStore
      .getState()
      .messages.find((m) => m.id === "user-2");
    expect(sent.files).toEqual(newestUser.files);
  });
});
