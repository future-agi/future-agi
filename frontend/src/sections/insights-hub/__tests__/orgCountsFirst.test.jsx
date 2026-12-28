import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

import axios from "src/utils/axios";
import { REFRESH_POLL_MS } from "src/sections/topics/explore/api/refreshing";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import { heldPlaces, orgMatchCount, orgPage } from "../orgOverviewModel";
import { useOrgPage } from "../useOrgPage";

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
  movers: [{ topic_id: "t1" }, { topic_id: "t2" }],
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

// The page's read as All projects makes it: what it shows.
const usePage = (filters) => useOrgPage(RANGE, true, filters).page;

function renderPage(initial, client = new QueryClient()) {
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

describe("All projects served while a newer page is built", () => {
  it("is asked for again until the newer one is in", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(axios.get)
        .mockReset()
        .mockResolvedValueOnce({
          data: { result: { ...COUNTS, refreshing: true } },
        })
        .mockResolvedValue({ data: { result: UNFILTERED } });
      const { result } = renderPage([]);
      await waitFor(() =>
        expect(result.current.data?.total).toEqual(COUNTS.total),
      );
      await vi.advanceTimersByTimeAsync(REFRESH_POLL_MS);
      await waitFor(() => expect(result.current.data).toEqual(UNFILTERED));
      await vi.advanceTimersByTimeAsync(3 * REFRESH_POLL_MS);
      expect(axios.get).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  // The Filter panel's footer is read out as it changes: it went back to
  // "Counting…" on each of those reads.
  it("keeps its filters' count meanwhile", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const newer = { sessions: 160000, matched_sessions: 58100 };
      let polls = 0;
      vi.mocked(axios.get)
        .mockReset()
        .mockImplementation(async (_path, config) => {
          if (config.params.part) return { data: { result: COUNTS } };
          // Slow enough for the page to be drawn while it is out.
          await new Promise((resolve) => setTimeout(resolve, 500));
          polls += 1;
          return {
            data: {
              result:
                polls < 4
                  ? { ...FULL, refreshing: true }
                  : { ...FULL, total: newer },
            },
          };
        });
      const said = [];
      const client = new QueryClient();
      renderHook(
        () => {
          const { org, page } = useOrgPage(RANGE, true, MODEL);
          const count = orgMatchCount(MODEL, org, page);
          said.push(count.pending ? "Counting…" : count.matched);
        },
        {
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>
              {children}
            </QueryClientProvider>
          ),
        },
      );
      for (let poll = 0; poll < 5; poll += 1) {
        await act(() => vi.advanceTimersByTimeAsync(REFRESH_POLL_MS + 500));
      }
      await waitFor(() => expect(said.at(-1)).toBe(58100));
      expect(polls).toBe(4);
      // Each count said once, in order.
      expect(said.filter((count, i) => count !== said[i - 1])).toEqual([
        "Counting…",
        58084,
        58100,
      ]);
    } finally {
      vi.useRealTimers();
    }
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
    // Neither is in: the last read's rows, counting, its two movers'
    // places held.
    expect(result.current.data).toEqual(UNFILTERED);
    expect(result.current.counting).toBe(true);
    expect(result.current.held).toEqual({ shared: [], movers: 2 });

    await act(async () => reads.counts.resolve({ data: { result: COUNTS } }));
    await waitFor(() => expect(result.current.partial).toBe(true));
    expect(result.current.data).toEqual(COUNTS);
    expect(result.current.counting).toBe(false);
    // The last read's two movers keep their places.
    expect(result.current.held).toEqual({ shared: [], movers: 2 });

    await act(async () => reads.all.resolve({ data: { result: FULL } }));
    await waitFor(() => expect(result.current.partial).toBe(false));
    expect(result.current.data).toEqual(FULL);
    expect(result.current.held).toBeNull();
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

  it("asks for no counts when the full read for those filters is in", async () => {
    const client = new QueryClient();
    const key = topicsKeys.org({
      view: "overview",
      ...RANGE,
      filters: JSON.stringify(MODEL),
    });
    client.setQueryData(key, FULL);
    const { result } = renderPage(MODEL, client);
    expect(result.current.data).toEqual(FULL);
    expect(result.current.partial).toBe(false);
    expect(axios.get).not.toHaveBeenCalled();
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

describe("orgMatchCount", () => {
  it("counts nothing without filters, or once the read failed", () => {
    const page = { counting: false, data: FULL };
    expect(orgMatchCount([], {}, page)).toBeNull();
    expect(orgMatchCount(MODEL, { isError: true }, page)).toBeNull();
    expect(orgMatchCount(MODEL, {}, { counting: true })).toEqual({
      pending: true,
    });
    expect(orgMatchCount(MODEL, { isFetching: true }, page)).toEqual({
      matched: 58084,
      total: 159920,
      many: "sessions",
    });
  });
});

describe("orgPage", () => {
  const before = { data: UNFILTERED, isPlaceholderData: true };
  const none = { data: undefined, isPlaceholderData: false };

  it("shows the full read without filters, with no partial state", () => {
    const page = orgPage(false, { data: FULL }, { data: COUNTS });
    expect(page).toMatchObject({ data: FULL, partial: false });
    expect(page.counting).toBe(false);
    expect(page.held).toBeNull();
  });

  it("counts on the last read's rows until either read is in", () => {
    const page = orgPage(true, before, none);
    expect(page).toMatchObject({ data: UNFILTERED, counting: true });
    expect(page.partial).toBe(false);
  });

  it("shows the counts while the full read is out, the full read after", () => {
    const partial = orgPage(true, before, { data: COUNTS });
    expect(partial).toMatchObject({ data: COUNTS, partial: true });
    expect(partial.held).toEqual({ shared: [], movers: 2 });
    const full = orgPage(true, { data: FULL }, { data: COUNTS });
    expect(full).toMatchObject({ data: FULL, partial: false });
    // Without a last read, no place is held.
    expect(orgPage(true, none, { data: COUNTS }).held).toEqual({
      shared: [],
      movers: 0,
    });
  });

  it("holds each shared group's parts, a second line where a part names its own topic", () => {
    const shared = [
      {
        name: "Talk to a human",
        per_project: [
          { name: "Talk to a human" },
          { name: "Speak to a nurse" },
        ],
      },
      { name: "Refunds", per_project: [{ name: "Refunds" }] },
    ];
    const last = { ...UNFILTERED, shared_topics: shared };
    const held = { shared: [[false, true], [false]], movers: 2 };
    expect(heldPlaces(last)).toEqual(held);
    // Held while counting and while only the counts are in, alike.
    const prior = { data: last, isPlaceholderData: true };
    expect(orgPage(true, prior, none).held).toEqual(held);
    expect(orgPage(true, prior, { data: COUNTS }).held).toEqual(held);
  });
});
