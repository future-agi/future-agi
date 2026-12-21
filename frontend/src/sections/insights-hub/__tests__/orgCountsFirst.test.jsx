import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

import axios from "src/utils/axios";
import { useOrgOverview } from "src/sections/topics/explore/live/customize/customizeApi";
import { orgPage } from "../orgOverviewModel";

// All projects under a filter: the counts read is sent beside the full
// read, paints first, and gives way to the full read when it lands.

const RANGE = {
  start: "2026-12-10T19:00:00.000Z",
  end: "2026-12-17T19:00:00.000Z",
};
const MODEL = [
  {
    column_id: "model",
    filter_config: {
      filter_type: "text",
      filter_op: "in",
      filter_value: ["claude-haiku-5-5"],
    },
  },
];
const row = (extra) => ({
  project_id: "p1",
  name: "support-agent",
  topics_live: true,
  matched: true,
  sessions: 58084,
  sessions_all: 159920,
  ...extra,
});
const UNFILTERED = {
  projects: [row({ sessions: 159920, new_topics: 2 })],
  total: { sessions: 159920, matched_sessions: 159920 },
  shared_topics: [],
  movers: [],
};
const COUNTS = {
  projects: [row({ new_topics: null, worth_a_look: null })],
  total: { sessions: 159920, matched_sessions: 58084 },
  shared_topics: [],
  movers: [],
};
const WORTH = { text: "Refund status dropped" };
const FULL = {
  projects: [row({ new_topics: 1, worth_a_look: WORTH })],
  total: { sessions: 159920, matched_sessions: 58084 },
  shared_topics: [],
  movers: [{ topic_id: "t1" }],
};

// A read's answer, settled by the test.
function deferred() {
  const out = {};
  out.promise = new Promise((resolve, reject) => {
    out.resolve = resolve;
    out.reject = reject;
  });
  return out;
}

function usePage(filters) {
  const filtered = filters.length > 0;
  const full = useOrgOverview(RANGE, true, undefined, filters);
  const counts = useOrgOverview(RANGE, filtered, undefined, filters, "counts");
  return orgPage(filtered, full, counts);
}

function renderPage(initial) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(({ filters }) => usePage(filters), {
    wrapper,
    initialProps: { filters: initial },
  });
}

// The part each read asked for, in the order they went out.
const parts = () =>
  vi.mocked(axios.get).mock.calls.map(([, config]) => config.params.part);

let reads;
beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  reads = { all: deferred(), counts: deferred() };
  vi.mocked(axios.get).mockImplementation((_path, config) => {
    if (!config.params.filters) {
      return Promise.resolve({ data: { result: UNFILTERED } });
    }
    return reads[config.params.part ?? "all"].promise;
  });
});

describe("All projects' counts first", () => {
  it("asks for no counts without filters", async () => {
    const { result } = renderPage([]);
    await waitFor(() => expect(result.current.data).toEqual(UNFILTERED));
    expect(result.current.counting).toBe(false);
    expect(result.current.partial).toBe(false);
    expect(parts()).toEqual([undefined]);
  });

  it("paints the counts while the full read is out, then the full read in place", async () => {
    const { result, rerender } = renderPage([]);
    await waitFor(() => expect(result.current.data).toEqual(UNFILTERED));

    rerender({ filters: MODEL });
    // Both reads go out at once: the full one, and the counts beside it.
    await waitFor(() => expect(parts()).toHaveLength(3));
    expect(parts().filter((part) => part === "counts")).toHaveLength(1);
    // Neither is in: the last read's rows, counting.
    expect(result.current.data).toEqual(UNFILTERED);
    expect(result.current.counting).toBe(true);

    await act(async () => reads.counts.resolve({ data: { result: COUNTS } }));
    await waitFor(() => expect(result.current.partial).toBe(true));
    expect(result.current.data).toEqual(COUNTS);
    expect(result.current.counting).toBe(false);

    await act(async () => reads.all.resolve({ data: { result: FULL } }));
    await waitFor(() => expect(result.current.partial).toBe(false));
    expect(result.current.data).toEqual(FULL);
    // The numbers painted first are the full read's: nothing jumps.
    const [counted] = COUNTS.projects;
    const [shown] = result.current.data.projects;
    expect(result.current.data.total).toEqual(COUNTS.total);
    expect(shown.sessions).toBe(counted.sessions);
  });

  it("keeps the full read once it is in, though the counts land after it", async () => {
    const { result } = renderPage(MODEL);
    await act(async () => reads.all.resolve({ data: { result: FULL } }));
    await waitFor(() => expect(result.current.data).toEqual(FULL));
    await act(async () => reads.counts.resolve({ data: { result: COUNTS } }));
    expect(result.current.data).toEqual(FULL);
    expect(result.current.partial).toBe(false);
  });

  it("keeps counting when the counts read fails, until the full read lands", async () => {
    const { result } = renderPage(MODEL);
    await act(async () => reads.counts.reject(new Error("refused")));
    expect(result.current.counting).toBe(true);
    await act(async () => reads.all.resolve({ data: { result: FULL } }));
    await waitFor(() => expect(result.current.data).toEqual(FULL));
    expect(result.current.counting).toBe(false);
  });
});

describe("orgPage", () => {
  const before = { data: UNFILTERED, isPlaceholderData: true };
  const none = { data: undefined, isPlaceholderData: false };

  it("shows the full read without filters, with no partial state", () => {
    const page = orgPage(false, { data: FULL }, { data: COUNTS });
    expect(page).toEqual({ data: FULL, counting: false, partial: false });
  });

  it("counts on the last read's rows until either read is in", () => {
    const page = orgPage(true, before, none);
    expect(page).toEqual({ data: UNFILTERED, counting: true, partial: false });
  });

  it("shows the counts while the full read is out, the full read after", () => {
    const partial = orgPage(true, before, { data: COUNTS });
    expect(partial).toEqual({ data: COUNTS, counting: false, partial: true });
    const full = orgPage(true, { data: FULL }, { data: COUNTS });
    expect(full).toEqual({ data: FULL, counting: false, partial: false });
  });
});
