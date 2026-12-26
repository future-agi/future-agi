// The bar above a connected Studio follows its server: omega dev that stops, and
// one that starts again. The frame itself sends no message for either.
import { act, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LOOK_EVERY_MS, useServerStopped } from "../use-server-stopped";
import {
  HELLO,
  SERVER,
  TOKEN,
  frame,
  fromChild,
  planLink,
  renderStudio,
  resetStudioTestState,
  spyOnFrame,
} from "./studio-test-utils";

const realFetch = globalThis.fetch;
const bar = () => screen.getByTestId("studio-status");
const next = () => act(() => vi.advanceTimersByTimeAsync(LOOK_EVERY_MS));

let running;
beforeEach(() => {
  resetStudioTestState();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  running = true;
  globalThis.fetch = vi.fn(async () => {
    if (!running) throw new TypeError("Failed to fetch");
    return new Response();
  });
});
afterEach(() => {
  vi.useRealTimers();
  globalThis.fetch = realFetch;
});

async function connect() {
  planLink();
  renderStudio();
  spyOnFrame();
  await fromChild(frame(), HELLO);
  await fromChild(frame(), { type: "embed.gate", state: "ready" });
  expect(bar()).toHaveTextContent("Connected");
}

describe("the bar above Studio", () => {
  it("says that the connection is lost, and that it is back", async () => {
    await connect();
    await next();
    expect(bar()).toHaveTextContent("Connected");

    running = false;
    await next();
    // One look alone is omega dev starting itself anew.
    expect(bar()).toHaveTextContent("Connected");
    await next();
    expect(bar()).toHaveTextContent("Connection lost");
    expect(bar()).toHaveAttribute("data-state", "lost");
    // Studio's own page stays: it reconnects by itself.
    expect(frame()).toBeInTheDocument();

    running = true;
    await next();
    expect(bar()).toHaveTextContent("Connected");
    expect(bar()).toHaveAttribute("data-state", "connected");
  });

  it("sends neither the key nor credentials with a look", async () => {
    await connect();
    await next();
    expect(globalThis.fetch).toHaveBeenCalled();
    for (const [url, init] of globalThis.fetch.mock.calls) {
      expect(url).toBe(`${SERVER}/studio/v1/openapi.json`);
      expect(init).toMatchObject({
        method: "HEAD",
        mode: "no-cors",
        credentials: "omit",
      });
      expect(JSON.stringify([url, init])).not.toContain(TOKEN);
    }
  });

  it("stays as it is where the browser lets no such request out", async () => {
    running = false;
    await connect();
    for (let look = 0; look < 4; look += 1) await next();
    expect(bar()).toHaveTextContent("Connected");
  });

  it.each([
    ["app.futureagi.com", "prompt", 0],
    ["app.futureagi.com", "granted", 2],
    // The browser says so here as well, and never asks a page of this computer.
    ["localhost", "prompt", 2],
  ])(
    "on %s with the permission at %s it looks %i times",
    async (page, state, looks) => {
      Object.defineProperty(navigator, "permissions", {
        configurable: true,
        value: { query: async () => ({ state }) },
      });
      try {
        const { result } = renderHook(() =>
          useServerStopped(SERVER, true, page),
        );
        await next();
        expect(globalThis.fetch).toHaveBeenCalledTimes(looks);
        expect(result.current).toBe(false);
      } finally {
        delete navigator.permissions;
      }
    },
  );

  it("does not ask while nobody sees the page, nor after it is left", async () => {
    await connect();
    const visible = vi
      .spyOn(document, "visibilityState", "get")
      .mockReturnValue("hidden");
    const before = globalThis.fetch.mock.calls.length;
    await next();
    await next();
    expect(globalThis.fetch.mock.calls.length).toBe(before);
    visible.mockRestore();
    await act(async () => {
      screen.getByTestId("studio-disconnect").click();
    });
    await next();
    await next();
    expect(globalThis.fetch.mock.calls.length).toBe(before);
  });
});
