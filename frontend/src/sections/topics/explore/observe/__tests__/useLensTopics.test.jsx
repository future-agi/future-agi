import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

const reads = vi.hoisted(() => ({ calls: [] }));

vi.mock("src/sections/insights-hub/insightsHubFlag", () => ({
  useInsightsHubEnabled: () => true,
}));
vi.mock("../../live/liveApi", () => ({
  readLiveTopics: (kind, params) => {
    reads.calls.push({ kind, params });
    return Promise.resolve({ topics: [] });
  },
}));

import { useLensTopics } from "../useObserveTopicColumn";

const HOUR_MS = 3600000;
const LENSES = [{ id: "want" }, { id: "short" }];

function wrapper({ children }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

afterEach(() => {
  reads.calls = [];
  vi.useRealTimers();
});

describe("the Topic column menu's reads", () => {
  // Without a window each open read a new one (to the second), so every
  // open was a full read of each grouping.
  it("ask for the Topics tab's 7 days to the next whole hour", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-20T04:41:07Z"));
    renderHook(() => useLensTopics("p1", LENSES, true), { wrapper });
    await waitFor(() => expect(reads.calls).toHaveLength(2));
    const [want, short] = reads.calls.map((call) => call.params);
    expect(want).toMatchObject({
      project_id: "p1",
      lens: "want",
      start: "2026-12-13T05:00:00.000Z",
      end: "2026-12-20T05:00:00.000Z",
    });
    expect(short.end).toBe(want.end);
    expect(Date.parse(want.end) % HOUR_MS).toBe(0);
  });

  it("reads nothing while the menu is closed", () => {
    renderHook(() => useLensTopics("p1", LENSES, false), { wrapper });
    expect(reads.calls).toHaveLength(0);
  });
});
