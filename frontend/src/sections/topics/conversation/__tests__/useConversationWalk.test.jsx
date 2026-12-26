import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: { get: h.get } }));

import useConversationWalk, {
  WALK_PAGE,
  useOpened,
} from "../useConversationWalk";

const ids = Array.from({ length: 45 }, (_, k) => `u${k}`);
const range = { start: "2026-12-01", end: "2026-12-08" };
const answers = (result) => Promise.resolve({ data: { result } });

let asked;
const sessions = (match) =>
  asked.filter(
    ({ url, params }) => url.includes("/sessions/") && match(params),
  );
const transcripts = () =>
  asked
    .filter(({ url }) => url.endsWith("/transcript/"))
    .map(({ params }) => params.unit_id);

beforeEach(() => {
  localStorage.clear();
  asked = [];
  h.get.mockReset();
  h.get.mockImplementation((url, { params, signal }) => {
    asked.push({ url, params, signal });
    if (url.endsWith("/transcript/")) {
      return answers({ unit_id: params.unit_id });
    }
    if (params.kind === "ids") return answers({ ids, total: 45, rows: [] });
    const rows = ids
      .slice(params.offset, params.offset + params.page_size)
      .map((id) => ({ unit_id: id, words: Boolean(params.words) }));
    return answers({ rows, total: 45 });
  });
});

function mount(id, props = {}) {
  const client = new QueryClient();
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  wrapper.propTypes = { children: PropTypes.node };
  return renderHook(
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

  it("starts at the first for a conversation outside the time range", async () => {
    const { result } = mount("elsewhere");
    await waitFor(() => expect(result.current.index).toBe(-1));
    expect(result.current.prevId).toBeNull();
    expect(result.current.nextId).toBe("u0");
  });

  it("goes only through those that ended badly when opened from them", async () => {
    const { result } = mount("u3", { endedBadly: true });
    await waitFor(() => expect(result.current.index).toBe(3));
    const all = sessions(() => true);
    expect(all.every(({ params }) => params.ended_badly === true)).toBe(true);
  });

  it("counts both choices for the list, and goes on after one that did not end badly", async () => {
    const bad = ["u3", "u12", "u30"];
    const answered = h.get.getMockImplementation();
    h.get.mockImplementation((url, options) => {
      const { kind, ended_badly: badly } = options.params;
      if (kind !== "ids" || !badly) return answered(url, options);
      asked.push({ url, ...options });
      return answers({ ids: bad, total: 3, rows: [] });
    });
    const { result, rerender } = mount("u5");
    await waitFor(() => expect(result.current.index).toBe(5));
    // How many ended badly is asked for only when the list is open.
    expect(sessions((params) => params.ended_badly)).toHaveLength(0);
    expect(result.current.counts).toEqual({ every: 45, badly: undefined });
    act(() => result.current.show([0]));
    await waitFor(() =>
      expect(result.current.counts).toEqual({ every: 45, badly: 3 }),
    );
    rerender({ id: "u5", endedBadly: true });
    expect(result.current).toMatchObject({
      ids: bad,
      total: 3,
      index: -1,
      stand: 1,
      prevId: "u3",
      nextId: "u12",
    });
    rerender({ id: "u12", endedBadly: true });
    expect(result.current).toMatchObject({
      index: 1,
      stand: 1,
      prevId: "u3",
      nextId: "u30",
    });
    rerender({ id: "u40", endedBadly: true });
    expect(result.current).toMatchObject({ prevId: "u30", nextId: null });
  });

  it("reads the neighbours ahead once the open one is there", async () => {
    const { result, rerender } = mount("u5", { loaded: false });
    await waitFor(() => expect(result.current.index).toBe(5));
    expect(transcripts()).toEqual([]);
    rerender({ id: "u5", loaded: true });
    await waitFor(() => expect(transcripts()).toEqual(["u6", "u4"]));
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
    expect(left.map(({ signal }) => signal.aborted)).toEqual([true, true]);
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
