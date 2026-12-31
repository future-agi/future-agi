import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ prefetch: vi.fn(), config: vi.fn() }));
vi.mock("../liveApi", () => ({
  prefetchLiveRead: (...args) => h.prefetch(...args),
}));
vi.mock("../../api/configApi", () => ({
  fetchTopicsConfig: (...args) => h.config(...args),
}));
vi.mock("../LiveMap", () => ({ default: () => null }));

import { useEarlyMapRead } from "../earlyMapRead";
import { mapReadParams } from "../liveModel";

// The full map's read starts as the hub opens on it, once Topics settings
// confirm the project is live, on the key the map reads: the window to the
// next whole hour, Past 7D, What users want.

const LIVE = { project_id: "p1", status: "live" };

let client;
// eslint-disable-next-line react/prop-types
function wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
const read = (landing, query) => {
  const params = new URLSearchParams(query);
  return renderHook(() => useEarlyMapRead("p1", landing, params), { wrapper });
};

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.prefetch.mockReset();
  h.config.mockReset();
  h.config.mockResolvedValue(LIVE);
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-19T10:20:00Z"));
});
afterEach(() => vi.useRealTimers());

describe("the full map's early read", () => {
  it("starts on the map's own window, period and grouping when Topics is live", async () => {
    read(true, "view=map");
    await waitFor(() => expect(h.prefetch).toHaveBeenCalledTimes(1));
    expect(h.config).toHaveBeenCalledWith("p1", expect.anything(), {
      upgradeRefusalHandled: true,
    });
    expect(h.prefetch).toHaveBeenCalledWith(
      client,
      "map",
      mapReadParams({
        projectId: "p1",
        lens: "want",
        end: "2026-12-19T11:00:00.000Z",
        days: "7",
        filters: [],
      }),
    );
    expect(h.prefetch.mock.calls[0][2].start).toBe("2026-12-12T11:00:00.000Z");
  });

  it("reads the grouping and What the AI did the address names", async () => {
    read(true, "view=map&lens=short");
    read(true, "view=map&map=did");
    await waitFor(() => expect(h.prefetch).toHaveBeenCalledTimes(2));
    expect(h.prefetch.mock.calls.map((call) => call[2].lens)).toEqual([
      "short",
      "did",
    ]);
  });

  it("starts nothing off the map, under filters, or below a tab", async () => {
    read(true, "view=bars");
    read(true, "view=map&cohort=c1");
    read(false, "view=map");
    await Promise.resolve();
    expect(h.config).not.toHaveBeenCalled();
    expect(h.prefetch).not.toHaveBeenCalled();
  });

  it.each(["off", "backfilling", "paused_credits"])(
    "starts no map prefetch when Topics config status is %s",
    async (status) => {
      h.config.mockResolvedValue({ project_id: "p1", status });
      read(true, "view=map");
      await waitFor(() => expect(h.config).toHaveBeenCalledTimes(1));
      await Promise.resolve();
      expect(h.prefetch).not.toHaveBeenCalled();
    },
  );
});
