import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  advance,
  fixture,
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
import { useFalconSocket } from "../useFalconSocket";

describe("useFalconSocket final close codes end client stream", () => {
  beforeEach(() => {
    fixture.store.currentConversationId = "conv-final-close";
    fixture.store.messages = [
      {
        id: "msg-1",
        role: "assistant",
        content: "partial",
        tool_calls: [],
      },
    ];
    fixture.store.isStreaming = true;
    fixture.store.streamingMessageId = "msg-1";
    fixture.store.setStreaming = vi.fn((streaming) => {
      fixture.store.isStreaming = streaming;
    });
    fixture.store.updateMessage = vi.fn();
    fixture.store.setActiveSkill = vi.fn();
  });

  it.each([4001, 4002, 4404])(
    "calls setStreaming(false) and does not reconnect when close code %i arrives mid-run",
    async (code) => {
      renderHook(() => useFalconSocket());
      await flush();

      expect(sockets).toHaveLength(1);
      const ws = sockets[0];
      ws.readyState = WebSocket.OPEN;

      act(() => {
        ws.onclose?.({ code });
      });

      expect(fixture.store.setStreaming).toHaveBeenCalledWith(false);
      expect(fixture.store.isStreaming).toBe(false);

      await advance(60000);
      await flush();
      expect(sockets).toHaveLength(1);
    },
  );
});
