import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: { get: h.get } }));

import useConversationWalk, {
  awayWords,
  BADLY,
  WALK_PAGE,
  useOpened,
} from "../useConversationWalk";

const ids = Array.from({ length: 45 }, (_, k) => `u${k}`);
const range = { start: "2026-12-01", end: "2026-12-08" };
const answers = (result) => Promise.resolve({ data: { result } });

let asked;
// What the list holds now, and how many the server says there are.
let listed;
let held;
const sessions = (match) =>
  asked.filter(
    ({ url, params }) => url.includes("/sessions/") && match(params),
  );
// The words read ahead, or with `false` the readings.
const transcripts = (words) =>
  asked
    .filter(
      ({ url, params }) =>
        url.endsWith("/transcript/") && params.words === words,
    )
    .map(({ params }) => params.unit_id);

beforeEach(() => {
  localStorage.clear();
  asked = [];
  listed = ids;
  held = null;
  h.get.mockReset();
  h.get.mockImplementation((url, { params, signal }) => {
    asked.push({ url, params, signal });
    if (url.endsWith("/transcript/")) {
      return answers({ unit_id: params.unit_id });
    }
    const total = held ?? listed.length;
    if (params.kind === "ids") {
      return answers({ ids: listed, total, rows: [] });
    }
    const rows = listed
      .slice(params.offset, params.offset + params.page_size)
      .map((id) => ({ unit_id: id, words: Boolean(params.words) }));
    return answers({ rows, total });
  });
});

function mount(id, props = {}) {
  const client = new QueryClient();
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  wrapper.propTypes = { children: PropTypes.node };
  const hook = renderHook(
    (extra) =>
      useConversationWalk({
        projectId: "p1",
        topicId: "t1",
        range,
        lens: "want",
        loaded: true,
        ...props,
        ...extra,
      }),
    { wrapper, initialProps: { id } },
  );
  return { ...hook, client };
}

describe("the list a conversation was opened from", () => {
  it("knows its place, and what is before and after it", async () => {
    const { result, rerender } = mount("u20");
    expect(result.current.index).toBeNull();
    await waitFor(() => expect(result.current.index).toBe(20));
    expect(result.current).toMatchObject({
      total: 45,
      prevId: "u19",
      nextId: "u21",
    });
    // The page's own window, and the whole list.
    const [first] = sessions(({ kind }) => kind === "ids");
    expect(first.params).toMatchObject({ ...range, limit: 5000 });
    expect(first.params).not.toHaveProperty("ended_badly");
    // The rows of both pages it stands between: names for Prev and Next.
    await waitFor(() => expect(result.current.rowAt(19)?.unit_id).toBe("u19"));
    await waitFor(() => expect(result.current.rowAt(21)?.unit_id).toBe("u21"));
    rerender({ id: "u44" });
    expect(result.current.nextId).toBeNull();
    rerender({ id: "u0" });
    expect(result.current.prevId).toBeNull();
  });

  it("starts at the first for a conversation that never was in the list", async () => {
    const { result } = mount("elsewhere");
    await waitFor(() => expect(result.current.index).toBe(-1));
    expect(result.current.away).toBe("range");
    expect(awayWords(result.current.away)).toBe("Not in this time range");
    expect(result.current.prevId).toBeNull();
    expect(result.current.nextId).toBe("u0");
  });

  it("goes on from its place after a conversation was moved out of the topic", async () => {
    const { result, rerender, client } = mount("u20");
    await waitFor(() => expect(result.current.index).toBe(20));
    expect(result.current.away).toBe("");
    // Two are moved out, the open one and the one after it, and the list is
    // read again: by an Undo elsewhere, or as the tab comes back.
    listed = ids.filter((id) => !["u20", "u21"].includes(id));
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(result.current.index).toBe(-1));
    expect(result.current).toMatchObject({
      away: "left",
      stand: 20,
      prevId: "u19",
      nextId: "u22",
      total: 43,
    });
    expect(awayWords("left")).toBe("No longer in this topic");
    // The names of both are read.
    await waitFor(() => expect(result.current.rowAt(20)?.unit_id).toBe("u22"));
    rerender({ id: "u22" });
    expect(result.current).toMatchObject({ away: "", index: 20 });
    expect(result.current).toMatchObject({ prevId: "u19", nextId: "u23" });
    // Another window: there it has a place no more than any other.
    rerender({ id: "u20", range: { ...range, start: "2026-12-02" } });
    await waitFor(() => expect(result.current.away).toBe("range"));
  });

  it("ends after the last one that is left", async () => {
    const { result, client } = mount("u44");
    await waitFor(() => expect(result.current.index).toBe(44));
    listed = ids.slice(0, 44);
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(result.current.away).toBe("left"));
    expect(result.current).toMatchObject({ prevId: "u43", nextId: null });
  });

  it("does not claim another time range for one past those that are read", async () => {
    held = 6000;
    const { result } = mount("elsewhere");
    await waitFor(() => expect(result.current.away).toBe("past"));
    expect(awayWords("past")).toBe("Not among the newest 5,000");
  });

  it("goes only through those that ended badly when opened from them", async () => {
    const { result } = mount("u3", { only: BADLY });
    await waitFor(() => expect(result.current.index).toBe(3));
    expect(result.current.which).toBe("that ended badly");
    // Only what checks and counts the whole list is asked for all of it.
    const rows = sessions(({ kind }) => kind === "all");
    expect(rows.every(({ params }) => params.ended_badly === true)).toBe(true);
  });

  it("goes only through those that ended one way, in the project's words", async () => {
    const { result } = mount("u3", {
      only: "unresolved",
      labels: { unresolved: "Failed" },
    });
    await waitFor(() => expect(result.current.index).toBe(3));
    expect(result.current.which).toBe("failed");
    const rows = sessions(({ kind }) => kind === "all");
    expect(rows.every(({ params }) => params.outcome === "unresolved")).toBe(
      true,
    );
  });

  it("counts how they ended for the list, and goes on after one that did not end badly", async () => {
    const bad = ["u3", "u12", "u30"];
    const outcomes = { unresolved: 2, escalated: 1, resolved: 42 };
    const answered = h.get.getMockImplementation();
    h.get.mockImplementation((url, options) => {
      const { kind, ended_badly: badly, outcomes: counts } = options.params;
      if (kind !== "ids" || !(badly || counts)) return answered(url, options);
      asked.push({ url, ...options });
      return answers(
        counts
          ? { ids: ["u0"], total: 45, rows: [], outcomes }
          : { ids: bad, total: 3, rows: [] },
      );
    });
    const { result, rerender } = mount("u5");
    await waitFor(() => expect(result.current.index).toBe(5));
    // How many ended each way is asked for only when the list is open.
    expect(sessions((params) => params.outcomes)).toHaveLength(0);
    expect(result.current.counts).toEqual({ every: 45, outcomes: null });
    act(() => result.current.show([0]));
    await waitFor(() =>
      expect(result.current.counts).toEqual({ every: 45, outcomes, badly: 3 }),
    );
    rerender({ id: "u5", only: BADLY });
    await waitFor(() => expect(result.current.total).toBe(3));
    expect(result.current).toMatchObject({
      ids: bad,
      index: -1,
      away: "badly",
      stand: 1,
      prevId: "u3",
      nextId: "u12",
    });
    rerender({ id: "u12", only: BADLY });
    expect(result.current).toMatchObject({
      index: 1,
      stand: 1,
      prevId: "u3",
      nextId: "u30",
    });
    rerender({ id: "u40", only: BADLY });
    expect(result.current).toMatchObject({ prevId: "u30", nextId: null });
  });

  it("reads the neighbours ahead once the open one is there", async () => {
    const { result, rerender } = mount("u5", { loaded: false });
    await waitFor(() => expect(result.current.index).toBe(5));
    expect(transcripts()).toEqual([]);
    rerender({ id: "u5", loaded: true });
    await waitFor(() => expect(transcripts()).toEqual(["u6", "u4"]));
    // With the words what the AI made of them.
    expect(transcripts(false)).toEqual(["u6", "u4"]);
    // One further: only the new neighbour is read.
    rerender({ id: "u6", loaded: true });
    await waitFor(() => expect(transcripts()).toContain("u7"));
    expect(transcripts().filter((id) => id === "u5")).toHaveLength(1);
  });

  it("drops what it was reading ahead for a place one has left", async () => {
    const answered = h.get.getMockImplementation();
    h.get.mockImplementation((url, options) => {
      if (!url.endsWith("/transcript/")) return answered(url, options);
      asked.push({ url, ...options });
      return new Promise((_, reject) => {
        options.signal.addEventListener("abort", () =>
          reject(new Error("off")),
        );
      });
    });
    const { rerender } = mount("u5");
    await waitFor(() => expect(transcripts()).toEqual(["u6", "u4"]));
    rerender({ id: "u30" });
    await waitFor(() => expect(transcripts()).toContain("u31"));
    const left = asked.filter(({ params }) =>
      ["u4", "u6"].includes(params.unit_id),
    );
    expect(left).toHaveLength(4);
    expect(left.every(({ signal }) => signal.aborted)).toBe(true);
  });

  it("reads rows with their words only for the list itself", async () => {
    const { result } = mount("u5");
    await waitFor(() => expect(result.current.rowAt(5)).toBeTruthy());
    expect(sessions(({ words }) => words)).toHaveLength(0);
    act(() => result.current.show([0, 1]));
    await waitFor(() => expect(result.current.rowAt(5).words).toBe(true));
    expect(
      sessions(({ words }) => words).map(({ params }) => params.offset),
    ).toEqual([0, WALK_PAGE]);
  });
});

describe("the conversations opened before", () => {
  it("are kept per topic in this browser", () => {
    const { result, unmount } = renderHook(() => useOpened("t1"));
    act(() => result.current[1]("u1"));
    expect(result.current[0].has("u1")).toBe(true);
    unmount();
    expect(renderHook(() => useOpened("t1")).result.current[0].has("u1")).toBe(
      true,
    );
    expect(renderHook(() => useOpened("t2")).result.current[0].size).toBe(0);
  });

  it("are the same in the drawer and in the list behind it", () => {
    const list = renderHook(() => useOpened("t4"));
    const drawer = renderHook(() => useOpened("t4"));
    const other = renderHook(() => useOpened("t5"));
    act(() => drawer.result.current[1]("u1"));
    expect(list.result.current[0].has("u1")).toBe(true);
    expect(other.result.current[0].has("u1")).toBe(false);
    drawer.unmount();
    expect(list.result.current[0].has("u1")).toBe(true);
  });

  it("are remembered for this visit where nothing can be stored", () => {
    localStorage.setItem("insights-opened:t3", "{broken");
    const full = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("full");
      });
    const { result } = renderHook(() => useOpened("t3"));
    act(() => result.current[1]("u1"));
    full.mockRestore();
    expect(result.current[0].has("u1")).toBe(true);
  });
});
