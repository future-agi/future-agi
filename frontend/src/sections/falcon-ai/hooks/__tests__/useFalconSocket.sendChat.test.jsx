import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  flush,
  sockets,
} from "src/components/websocket/socket-recovery-fixture";
import { useFalconSocket } from "../useFalconSocket";

describe("useFalconSocket sendChat return value and non-replay contract", () => {
  it("returns true and sends payload when the WebSocket is OPEN", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flush();

    expect(sockets).toHaveLength(1);
    const ws = sockets[0];
    const sendSpy = vi.spyOn(ws, "send");
    ws.readyState = WebSocket.OPEN;

    let sent;
    act(() => {
      sent = result.current.sendChat("Analyze this trace", "conv-1", {
        page: "imagine",
        entity_id: "trace-1",
      });
    });

    expect(sent).toBe(true);
    expect(sendSpy).toHaveBeenCalledTimes(1);
    const parsed = JSON.parse(sendSpy.mock.calls[0][0]);
    expect(parsed).toMatchObject({
      type: "chat",
      message: "Analyze this trace",
      conversation_id: "conv-1",
      context: { page: "imagine", entity_id: "trace-1" },
    });
  });

  it("returns false when disconnected and does not replay cancelled chat on reopen", async () => {
    const { result } = renderHook(() => useFalconSocket());
    await flush();

    expect(sockets).toHaveLength(1);
    const ws = sockets[0];
    const sendSpy = vi.spyOn(ws, "send");
    ws.readyState = WebSocket.CLOSED;

    let sent;
    act(() => {
      sent = result.current.sendChat("Stale trace prompt", "conv-stale", {
        page: "imagine",
        entity_id: "trace-old",
      });
    });

    expect(sent).toBe(false);
    expect(sendSpy).not.toHaveBeenCalled();

    // Even when the socket opens later, the failed send must never replay.
    ws.readyState = WebSocket.OPEN;
    act(() => {
      ws.onopen?.();
    });
    expect(sendSpy).not.toHaveBeenCalled();
  });
});
