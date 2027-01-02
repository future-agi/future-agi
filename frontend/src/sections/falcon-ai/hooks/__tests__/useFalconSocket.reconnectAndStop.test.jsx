import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fixture,
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
import useFalconStore from "../../store/useFalconStore";
import { getConversation } from "../useFalconAPI";
import { useFalconSocket } from "../useFalconSocket";

describe("useFalconSocket reconnect deduplication and post-reconnect stop", () => {
  beforeEach(() => {
    const messages = [
      {
        id: "msg-1",
        role: "assistant",
        content: "",
        tool_calls: [],
      },
    ];
    fixture.store.currentConversationId = "conv-reconnect";
    fixture.store.messages = messages;
    fixture.store.isStreaming = true;
    fixture.store.streamingMessageId = "msg-1";
    fixture.store.appendTextDelta = vi.fn((messageId, delta) => {
      const target = fixture.store.messages.find((m) => m.id === messageId);
      if (target) target.content += delta;
    });
    fixture.store.setStreaming = vi.fn((streaming) => {
      fixture.store.isStreaming = streaming;
    });
    fixture.store.updateMessage = vi.fn();
    fixture.store.setActiveSkill = vi.fn();
  });

  it("shows 'one two three' without duplication across reconnect and clears streaming on done", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flush();

    const ws = sockets[0];
    const sendSpy = vi.spyOn(ws, "send");
    ws.readyState = WebSocket.OPEN;

    // 1. Receive 'one ' (seq=1) before disconnect.
    act(() => {
      ws.onmessage?.({
        data: JSON.stringify({
          type: "text_delta",
          seq: 1,
          data: {
            conversation_id: "conv-reconnect",
            message_id: "msg-1",
            delta: "one ",
          },
        }),
      });
    });

    // 2. Simulate reconnect open -> sends reconnect with last_seq=1.
    act(() => {
      ws.onopen?.();
    });

    const reconnectFrame = sendSpy.mock.calls
      .map(([raw]) => JSON.parse(raw))
      .find((frame) => frame.type === "reconnect");
    expect(reconnectFrame).toEqual({
      type: "reconnect",
      conversation_id: "conv-reconnect",
      last_seq: 1,
    });

    // 3. Duplicate seq=1 is ignored; seq=2 ('two '), seq=3 ('three'), and seq=4 ('done') apply once.
    act(() => {
      ws.onmessage?.({
        data: JSON.stringify({
          type: "reconnect_status",
          data: {
            conversation_id: "conv-reconnect",
            status: "running",
            event_count: 1,
          },
        }),
      });
      ws.onmessage?.({
        data: JSON.stringify({
          type: "text_delta",
          seq: 1,
          data: {
            conversation_id: "conv-reconnect",
            message_id: "msg-1",
            delta: "one ",
          },
        }),
      });
      ws.onmessage?.({
        data: JSON.stringify({
          type: "text_delta",
          seq: 2,
          data: {
            conversation_id: "conv-reconnect",
            message_id: "msg-1",
            delta: "two ",
          },
        }),
      });
      ws.onmessage?.({
        data: JSON.stringify({
          type: "text_delta",
          seq: 3,
          data: {
            conversation_id: "conv-reconnect",
            message_id: "msg-1",
            delta: "three",
          },
        }),
      });
      ws.onmessage?.({
        data: JSON.stringify({
          type: "done",
          seq: 4,
          data: {
            conversation_id: "conv-reconnect",
            message_id: "msg-1",
          },
        }),
      });
    });

    const state = useFalconStore.getState();
    expect(state.messages[0].content).toBe("one two three");
    expect(state.isStreaming).toBe(false);
    expect(result.current.sendStop).toBeTypeOf("function");
  });

  it("waits for server stopped acknowledgement before clearing streaming on sendStop", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flush();

    const ws = sockets[0];
    const sendSpy = vi.spyOn(ws, "send");
    ws.readyState = WebSocket.OPEN;

    act(() => {
      result.current.sendStop();
    });

    expect(JSON.parse(sendSpy.mock.calls[0][0])).toEqual({
      type: "stop",
      conversation_id: "conv-reconnect",
    });
    // Still streaming until the server acknowledges cancellation.
    expect(useFalconStore.getState().isStreaming).toBe(true);

    act(() => {
      ws.onmessage?.({
        data: JSON.stringify({
          type: "stopped",
          data: { conversation_id: "conv-reconnect" },
        }),
      });
    });

    expect(useFalconStore.getState().isStreaming).toBe(false);
    expect(fixture.store.updateMessage).toHaveBeenCalledWith("msg-1", {
      stopped: true,
    });
  });

  it("says that the model is slow until it is heard of again", async () => {
    fixture.store.updateMessage = vi.fn((id, change) => {
      Object.assign(
        fixture.store.messages.find((m) => m.id === id),
        change,
      );
    });
    renderHook(() => useFalconSocket());
    await flush();
    const ws = sockets[0];
    ws.readyState = WebSocket.OPEN;
    const frame = (type, data) =>
      act(() =>
        ws.onmessage?.({
          data: JSON.stringify({
            type,
            data: {
              conversation_id: "conv-reconnect",
              message_id: "msg-1",
              ...data,
            },
          }),
        }),
      );

    frame("model_slow", { message: "The model is slow." });
    expect(fixture.store.messages[0].waiting).toBe("The model is slow.");
    frame("text_delta", { delta: "Two" });
    expect(fixture.store.messages[0]).toMatchObject({
      content: "Two",
      waiting: null,
    });
  });

  const open = async () => {
    renderHook(() => useFalconSocket());
    await flush();
    const ws = sockets[0];
    ws.readyState = WebSocket.OPEN;
    return (type, data) =>
      act(() => ws.onmessage?.({ data: JSON.stringify({ type, data }) }));
  };

  it("does not call an answer unfinished when only its title was stopped", async () => {
    const frame = await open();
    frame("stopped", { conversation_id: "conv-reconnect", finished: true });
    expect(useFalconStore.getState().isStreaming).toBe(false);
    expect(fixture.store.updateMessage).not.toHaveBeenCalled();
  });

  it("leaves another chat alone when the answer to a reconnect comes late", async () => {
    const frame = await open();
    fixture.store.currentConversationId = null;
    fixture.store.isStreaming = false;
    const status = { conversation_id: "conv-reconnect" };
    frame("reconnect_status", { ...status, status: "running" });
    expect(useFalconStore.getState().isStreaming).toBe(false);
    fixture.store.currentConversationId = "other";
    fixture.store.isStreaming = true;
    frame("reconnect_status", { ...status, status: "none" });
    expect(useFalconStore.getState().isStreaming).toBe(true);
  });

  it("marks a reply that was stopped while the connection was lost", async () => {
    const frame = await open();
    const chat = { conversation_id: "conv-reconnect" };
    frame("reconnect_status", { ...chat, status: "cancelled" });
    frame("stopped", chat);
    expect(fixture.store.updateMessage).toHaveBeenCalledWith("msg-1", {
      stopped: true,
    });
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });

  it("frees a chat opened from the history when its reply fails", async () => {
    fixture.store.messages = [{ id: "q1", role: "user", content: "Essay?" }];
    fixture.store.streamingMessageId = null;
    fixture.store.addMessage = vi.fn((m) => fixture.store.messages.push(m));
    const frame = await open();
    const reply = { conversation_id: "conv-reconnect", message_id: "r1" };
    frame("text_delta", { ...reply, delta: "Rivers" });
    frame("error", { ...reply, error: "The AI model is busy right now." });
    expect(useFalconStore.getState().isStreaming).toBe(false);
    expect(fixture.store.updateMessage).toHaveBeenCalledWith("r1", {
      error: "The AI model is busy right now.",
    });
    expect(fixture.store.messages[1]).toMatchObject({ content: "Rivers" });
  });

  it("shows a reply as it is written in a chat that was just opened", async () => {
    fixture.store.messages = [{ id: "q1", role: "user", content: "Essay?" }];
    fixture.store.streamingMessageId = null;
    fixture.store.addMessage = vi.fn((m) => fixture.store.messages.push(m));
    fixture.store.setStreaming = vi.fn((streaming, id = null) => {
      fixture.store.isStreaming = streaming;
      fixture.store.streamingMessageId = id;
    });
    fixture.store.setMessages = vi.fn();
    const saved = { id: "r1", role: "assistant", content: "Rivers shape" };
    vi.mocked(getConversation).mockResolvedValue({
      result: { messages: [fixture.store.messages[0], saved] },
    });
    const frame = await open();
    const reply = { conversation_id: "conv-reconnect", message_id: "r1" };
    frame("text_delta", { ...reply, delta: "Rivers" });
    frame("text_delta", { ...reply, delta: " shape" });
    expect(fixture.store.messages).toHaveLength(2);
    expect(fixture.store.messages[1]).toMatchObject({
      content: "Rivers shape",
      isUnsaved: true,
    });
    // The saved one may have come in between, with these words in it already.
    frame("done", reply);
    await flush();
    expect(fixture.store.setMessages).toHaveBeenCalledTimes(1);
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });

  it("writes nothing into a reply that was saved before the page asked", async () => {
    fixture.store.messages = [
      { id: "q1", role: "user", content: "Essay?" },
      { id: "r1", role: "assistant", content: "Rivers" },
    ];
    fixture.store.streamingMessageId = null;
    const frame = await open();
    const reply = { conversation_id: "conv-reconnect", message_id: "r1" };
    frame("text_delta", { ...reply, delta: "Rivers" });
    expect(fixture.store.messages[1].content).toBe("Rivers");
    frame("done", reply);
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });

  it("loads what was saved of a stopped reply that is not on this page", async () => {
    // Opened from the history while it was being written.
    fixture.store.messages = [{ id: "q1", role: "user", content: "Essay?" }];
    fixture.store.streamingMessageId = null;
    fixture.store.setMessages = vi.fn();
    vi.mocked(getConversation).mockResolvedValue({
      result: {
        messages: [
          { id: "q1", role: "user", content: "Essay?" },
          { id: "r1", role: "assistant", content: "Rivers", stopped: true },
        ],
      },
    });
    renderHook(() => useFalconSocket());
    await flush();
    const ws = sockets[0];
    ws.readyState = WebSocket.OPEN;

    await act(async () => {
      ws.onmessage?.({
        data: JSON.stringify({
          type: "stopped",
          data: { conversation_id: "conv-reconnect" },
        }),
      });
    });

    expect(getConversation).toHaveBeenCalledWith("conv-reconnect");
    const [shown] = fixture.store.setMessages.mock.calls[0];
    expect(shown[1]).toMatchObject({ content: "Rivers", stopped: true });
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });

  it("asks again for frames this tab has seen when a chat is opened anew", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flush();
    const ws = sockets[0];
    ws.readyState = WebSocket.OPEN;
    const sendSpy = vi.spyOn(ws, "send");
    const delta = (seq, text) => ({
      data: JSON.stringify({
        type: "text_delta",
        seq,
        data: {
          conversation_id: "conv-reconnect",
          message_id: "msg-1",
          delta: text,
        },
      }),
    });
    act(() => ws.onmessage?.(delta(1, "one ")));
    act(() => ws.onmessage?.(delta(2, "two")));
    fixture.store.messages[0].content = "";

    act(() => {
      result.current.sendReconnect("conv-reconnect");
    });
    expect(JSON.parse(sendSpy.mock.calls.at(-1)[0]).last_seq).toBe(0);
    act(() =>
      ws.onmessage?.({
        data: JSON.stringify({
          type: "reconnect_status",
          data: {
            conversation_id: "conv-reconnect",
            status: "running",
            event_count: 2,
          },
        }),
      }),
    );
    act(() => ws.onmessage?.(delta(1, "one ")));
    act(() => ws.onmessage?.(delta(2, "two")));
    expect(useFalconStore.getState().messages[0].content).toBe("one two");
  });

  it("sendReconnect subscribes an already-open socket to a deep-linked running conversation", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flush();

    const ws = sockets[0];
    const sendSpy = vi.spyOn(ws, "send");
    ws.readyState = WebSocket.OPEN;

    let sent;
    act(() => {
      sent = result.current.sendReconnect("deep-linked-conv");
    });

    expect(sent).toBe(true);
    expect(JSON.parse(sendSpy.mock.calls[0][0])).toEqual({
      type: "reconnect",
      conversation_id: "deep-linked-conv",
      last_seq: 0,
    });

    sendSpy.mockClear();
    ws.readyState = WebSocket.CLOSED;

    act(() => {
      sent = result.current.sendReconnect("deep-linked-conv");
    });

    expect(sent).toBe(false);
    expect(sendSpy).not.toHaveBeenCalled();
  });
});
