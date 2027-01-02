import { act, renderHook } from "@testing-library/react";
import { enqueueSnackbar } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  advance,
  fixture,
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import {
  ACCOUNT_SWITCHED_CLOSE_CODE,
  ACCOUNT_SWITCHED_CLOSE_REASON,
  ACCOUNT_SWITCHED_MESSAGE,
} from "src/components/websocket/socket-auth";
import { useFalconSocket } from "../useFalconSocket";

describe("useFalconSocket final close codes end client stream", () => {
  beforeEach(() => {
    vi.mocked(enqueueSnackbar).mockClear();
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
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it("shows the reload message on a 4001 account_switched close", async () => {
    renderHook(() => useFalconSocket());
    await flush();

    const ws = sockets[0];
    ws.readyState = WebSocket.OPEN;

    act(() => {
      ws.onclose?.({
        code: ACCOUNT_SWITCHED_CLOSE_CODE,
        reason: ACCOUNT_SWITCHED_CLOSE_REASON,
      });
    });

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(ACCOUNT_SWITCHED_MESSAGE, {
      variant: "error",
      key: ACCOUNT_SWITCHED_CLOSE_REASON,
      preventDuplicate: true,
    });
  });
});
