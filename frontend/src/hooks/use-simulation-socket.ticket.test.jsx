import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import {
  advance,
  flush,
  refresh,
  sockets,
  success,
} from "src/components/websocket/socket-recovery-fixture";
import { useSimulationSocket } from "./use-simulation-socket";

it("retires a pending old-session ticket on refresh", async () => {
  let resolve;
  fetch.mockImplementationOnce(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  renderHook(() => useSimulationSocket("test", () => {}));
  const token = await refresh();
  await flush();
  expect(fetch.mock.calls[1][1].headers.Authorization).toBe(`Bearer ${token}`);
  expect(sockets).toHaveLength(1);
  await act(async () => resolve(success()));
  expect(sockets).toHaveLength(1);
});

it("reads the page again once a lost connection is back, and not before", async () => {
  const onUpdate = vi.fn();
  renderHook(() => useSimulationSocket("test", onUpdate));
  await flush();
  const first = sockets.at(-1);
  first.readyState = WebSocket.OPEN;
  await act(async () => first.onopen());
  // The page has just loaded: nothing was missed.
  expect(onUpdate).not.toHaveBeenCalled();

  first.readyState = WebSocket.CLOSED;
  await act(async () => first.onclose({ code: 1006 }));
  await advance(1000);
  const second = sockets.at(-1);
  expect(second).not.toBe(first);
  expect(onUpdate).not.toHaveBeenCalled();
  second.readyState = WebSocket.OPEN;
  await act(async () => second.onopen());
  expect(onUpdate).toHaveBeenCalledTimes(1);

  const data = { run_test_id: "test", test_execution_id: "run-2" };
  const message = JSON.stringify({ type: "simulation_update", data });
  await act(async () => second.onmessage({ data: message }));
  expect(onUpdate).toHaveBeenLastCalledWith(data);
});

it("bounds socket-close retries before any successful open", async () => {
  renderHook(() => useSimulationSocket("test", () => {}));
  await flush();
  for (let i = 0; i < 20; i += 1) {
    const socket = sockets.at(-1);
    socket.readyState = WebSocket.CLOSED;
    await act(async () => socket.onclose({ code: 1006 }));
    await advance(30000);
  }
  expect(fetch.mock.calls.length).toBeLessThanOrEqual(10);
});
