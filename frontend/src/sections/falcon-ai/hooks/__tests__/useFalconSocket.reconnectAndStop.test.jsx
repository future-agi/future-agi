import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fixture,
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
import useFalconStore from "../../store/useFalconStore";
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
