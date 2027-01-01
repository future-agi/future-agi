import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  prefetch: vi.fn(),
  config: vi.fn(),
  flag: { enabled: true, ready: true },
}));
vi.mock("../liveApi", () => ({
  prefetchLiveRead: (...args) => h.prefetch(...args),
}));
vi.mock("../LiveDashboard", () => ({ default: () => null }));
vi.mock("../../api/configApi", () => ({
  fetchTopicsConfig: (...args) => h.config(...args),
}));
vi.mock("src/sections/topics/why/whyExplainerFlag", () => ({
  useWhyExplainerFlag: () => h.flag,
}));

import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  landingAddress,
  landingReads,
  useEarlyOverviewRead,
} from "../earlyOverviewRead";

// QA: the Topics landing showed its cards 6.6-8.7 s after load although
// every read took under 2 s: the settings were asked for only after the
// project's details, and the list and cards only after the settings and
// the page's code. The landing's reads now start as the hub opens, on the
// keys the page reads under.

const LIVE = {
  project_id: "p1",
  status: "live",
  reading_mode: "model",
  lenses: [
    { id: "want", name: "What users want" },
    { id: "short", name: "Where AI falls short" },
    { id: "feel", name: "How users feel" },
  ],
};
const WEEK = {
  start: "2026-12-12T11:00:00.000Z",
  end: "2026-12-19T11:00:00.000Z",
};

let client;
// eslint-disable-next-line react/prop-types
function wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
const read = (landing, query) => {
  const params = new URLSearchParams(query);
  return renderHook(() => useEarlyOverviewRead("p1", landing, params), {
    wrapper,
  });
};
const kinds = () => h.prefetch.mock.calls.map((call) => call[1]);

beforeEach(() => {
  client = new QueryClient();
  h.prefetch.mockReset();
  h.config.mockReset();
  h.config.mockResolvedValue(LIVE);
  h.flag = { enabled: true, ready: true };
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-19T10:20:00Z"));
});
afterEach(() => vi.useRealTimers());

describe("the Topics landing's early reads", () => {
  it("reads the settings, then the grouping's measures, list and cards on the page's keys", async () => {
    read(true, "");
    await waitFor(() =>
      expect(kinds()).toEqual(["measures", "overview", "changes"]),
    );
    expect(h.config).toHaveBeenCalledWith("p1", expect.anything(), {
      upgradeRefusalHandled: true,
    });
    const scope = {
      project_id: "p1",
      lens: "want",
      measure: "resolution_rate",
      ...WEEK,
      filters: [],
      compare: "prev7",
    };
    expect(h.prefetch.mock.calls[0][2]).toEqual({
      project_id: "p1",
      lens: "want",
    });
    expect(h.prefetch.mock.calls[1][2]).toEqual({ ...scope, with_why: true });
    expect(h.prefetch.mock.calls[2][2]).toEqual(scope);
    // The settings are kept where the page reads them.
    expect(client.getQueryData(["topics", "p1", "config"])).toEqual(LIVE);
  });

  it("reads the grouping the address names, and the feel picture's requests", async () => {
    read(true, "lens=feel");
    await waitFor(() => expect(kinds()).toHaveLength(4));
    expect(h.prefetch.mock.calls[1][2].lens).toBe("feel");
    expect(h.prefetch.mock.calls[3][2]).toEqual({
      project_id: "p1",
      lens: "want",
      measure: "frustrated_share",
      ...WEEK,
      filters: [],
      compare: "prev7",
      sort: "measure",
    });
  });

  it("asks without releases when the page reads none", async () => {
    h.flag = { enabled: false, ready: true };
    read(true, "lens=short");
    await waitFor(() => expect(kinds()).toHaveLength(3));
    expect(h.prefetch.mock.calls[1][2]).toMatchObject({
      lens: "short",
      measure: "ended_badly",
      with_why: false,
    });
  });

  // A build that checks requests against the contract refuses a read that
  // does not keep to it, and the page then has no list at all.
  it("asks for what the contract takes", () => {
    const reads = landingReads({
      projectId: "11111111-1111-4111-8111-111111111111",
      config: LIVE,
      now: Date.now(),
      withWhy: true,
    });
    reads.forEach(([kind, params]) => {
      const checked = validateContractedRequestConfig({
        method: "get",
        url: `/tracer/topics/${kind}/`,
        // As liveApi sends them: no filters, no parameter.
        params: { ...params, filters: undefined },
      });
      expect(checked.error?.message ?? "ok").toBe("ok");
    });
  });

  it("starts nothing off the landing, or on an address with its own choices", async () => {
    read(false, "");
    for (const query of ["view=time", "sort=name", "measure=cost", "cohort=k"])
      read(true, query);
    h.flag = { enabled: true, ready: false };
    read(true, "");
    await Promise.resolve();
    expect(h.config).not.toHaveBeenCalled();
    expect(h.prefetch).not.toHaveBeenCalled();
  });

  it("reads no list while the first sort runs, or on Basic", () => {
    expect(
      landingReads({ projectId: "p1", config: LIVE, now: Date.now() }),
    ).toHaveLength(3);
    for (const config of [
      { ...LIVE, status: "backfilling" },
      { ...LIVE, reading_mode: "basic" },
      { ...LIVE, lenses: [] },
    ])
      expect(
        landingReads({ projectId: "p1", config, now: Date.now() }),
      ).toBeNull();
    const address = (query) => landingAddress(new URLSearchParams(query));
    expect(address("view=bars&lens=short")).toBe(true);
    expect(address("days=30")).toBe(false);
  });
});
