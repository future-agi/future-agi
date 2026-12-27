import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template) => template,
}));

import {
  answer,
  called,
  found,
  refund,
  said,
} from "../reading/__tests__/conversations";
import useUnitWords, { exchangesOf, stretchesOf } from "../useUnitWords";

const call = () =>
  answer([
    said(1, "agent", "Hello, how can I help?"),
    said(1, "user", "Where is my order?"),
    called(1, "orders.find", "{}", "", { error: "not found" }),
    said(1, "agent", "It has left the shop."),
    said(1, "user", "It has not"),
  ]);

describe("the turns of a run or a call", () => {
  it("are what the session query gives of a session", () => {
    const [first, second] = exchangesOf(refund());
    expect(first).toMatchObject({
      traceId: "t-1",
      index: 0,
      latencyMs: 1200,
      toolCount: 1,
      failedToolCount: 0,
      failedTools: [],
      failure: null,
      unavailable: [],
    });
    expect(first.messages.map((one) => one.role)).toEqual([
      "user",
      "tool",
      "agent",
    ]);
    expect(first.messages[1].tool).toMatchObject({
      name: "refund.create",
      kind: "tool",
      failed: false,
      result: '{"status": "pending"}',
    });
    expect(second).toMatchObject({ traceId: "t-2", index: 1 });
  });

  it("of a recorded call begin each time the caller speaks, in one trace", () => {
    const turns = exchangesOf(call());
    expect(turns.map((one) => [one.index, one.traceId])).toEqual([
      [0, "t-1"],
      [1, "t-1"],
      [2, "t-1"],
    ]);
    expect(turns[1]).toMatchObject({
      failedToolCount: 1,
      failedTools: ["orders.find"],
    });
    // One time is known of the whole call: it is the first turn's. How long
    // all of it took is no turn's.
    expect(turns.map((one) => Boolean(one.startedAt))).toEqual([
      true,
      false,
      false,
    ]);
    expect(turns.map((one) => one.latencyMs)).toEqual([null, null, null]);
  });

  it("count no tool calls where not all of them are listed", () => {
    const listed = { steps_unlisted: true };
    const [some, none, all] = exchangesOf(
      answer([
        said(1, "user", "Fix it"),
        called(1, "read", "{}", "ok"),
        called(1, "test", "{}", "", { error: "1 failed" }),
        said(1, "agent", "It is fixed.", listed),
        said(2, "user", "Really?", listed),
        said(3, "user", "And now?"),
        called(3, "read", "{}", "ok"),
        said(3, "agent", "Yes."),
      ]),
    );
    expect(some).toMatchObject({
      toolCount: null,
      failedToolCount: null,
      failedTools: ["test"],
    });
    // The calls that are here stay in their place.
    expect(some.messages.filter((one) => one.tool)).toHaveLength(2);
    expect(none.toolCount).toBeNull();
    expect(all).toMatchObject({ toolCount: 1, failedToolCount: 0 });
  });

  it("of a long call say how many messages are missing before them", () => {
    const turns = exchangesOf(
      answer([
        said(1, "user", "Where is my order?"),
        called(1, "orders.find", "{}", "on its way"),
        said(1, "agent", "It has left the shop."),
        said(1, "agent", "It comes tomorrow.", { omitted_before: 12 }),
        said(1, "user", "Thank you"),
        said(1, "agent", "Bye.", { steps_unlisted: true }),
        said(1, "user", "Bye"),
      ]),
    );
    expect(turns.map((one) => [one.omittedBefore, one.toolCount])).toEqual([
      [0, null],
      // What the note of the steps left out is of, this turn or the next one,
      // is not told.
      [12, null],
      [0, null],
      [0, 0],
    ]);
    expect(turns[1].messages.map((one) => one.text)).toEqual([
      "It comes tomorrow.",
    ]);
  });

  it("of one trace have what the whole of it cost and took", () => {
    const [only] = exchangesOf(answer([said(1, "user", "Fix it")]));
    expect(only).toMatchObject({
      latencyMs: 1200,
      cost: 0.0021,
      tokens: 900,
    });
  });

  it("keep their place where turns before them were left out", () => {
    const turns = exchangesOf(
      answer([said(1, "user", "First"), said(7, "user", "Seventh")]),
    );
    expect(turns.map((one) => one.index)).toEqual([0, 6]);
    expect(stretchesOf(turns)).toEqual([
      [0, 0],
      [6, 6],
    ]);
  });
});

describe("its words and its reading", () => {
  let client;
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const mount = (options) =>
    renderHook(() => useUnitWords("u1", { projectId: "p1", ...options }), {
      wrapper,
    }).result;
  beforeEach(() => {
    vi.clearAllMocks();
    client = new QueryClient({
      defaultOptions: { queries: { retryDelay: 0 } },
    });
  });

  it("come in one answer, whole", async () => {
    http.get.mockResolvedValue({ data: { result: call() } });
    const result = mount({ lens: "short" });
    expect(result.current.words.status).toBe("waiting");
    await waitFor(() => expect(result.current.words.status).toBe("ready"));
    const { words, reading } = result.current;
    expect(words).toMatchObject({ total: 3, full: true, gone: null });
    expect(words.loaded).toEqual([[0, 2]]);
    expect(reading.reading).toMatchObject({
      lens: "short",
      unitId: call().unit_id,
    });
    expect(http.get).toHaveBeenCalledTimes(1);
  });

  it("lasted as long as the one trace says that they are, over the turn and as a whole", async () => {
    const lasts = async (data) => {
      client = new QueryClient();
      http.get.mockResolvedValue({ data: { result: data } });
      const result = mount();
      await waitFor(() => expect(result.current.words.status).toBe("ready"));
      const { facts, exchanges } = result.current.words;
      return [facts.durationMs, ...exchanges.map((one) => one.latencyMs)];
    };
    // What the reading noted when the trace was read is another number.
    const metrics = { ...found().metrics, duration_ms: 261_000 };
    const data = answer([said(1, "user", "Fix it")], {
      diagnosis: found({ metrics }),
    });
    expect(await lasts(data)).toEqual([1200, 1200]);
    // A trace that did not record it: the reading's number is all there is.
    const [first] = data.exchanges;
    const silent = { ...data, exchanges: [{ ...first, latency_ms: null }] };
    expect(await lasts(silent)).toEqual([261_000, null]);
  });

  it("have as many turns as traces, however many roots those have", async () => {
    const total = async (data) => {
      client = new QueryClient();
      http.get.mockResolvedValue({ data: { result: data } });
      const result = mount();
      await waitFor(() => expect(result.current.words.status).toBe("ready"));
      return result.current.words.total;
    };
    const metrics = { ...found().metrics, turns: 6 };
    const data = refund({ diagnosis: found({ metrics }) });
    expect(await total(data)).toBe(2);
    // One that the answer names and left out for its size.
    const named = { ...data.exchanges[1], turn: 3, trace_id: "t-3" };
    const more = { ...data, exchanges: [...data.exchanges, named] };
    expect(await total(more)).toBe(3);
  });

  it("say why there are none: not stored any more, or not to be shown", async () => {
    const gone = async (extra) => {
      client = new QueryClient();
      http.get.mockResolvedValue({
        data: { result: refund({ turns: [], text_missing: true, ...extra }) },
      });
      const result = mount();
      await waitFor(() => expect(result.current.words.status).toBe("ready"));
      // The reading stays: its quotes are all there is to check it against.
      expect(result.current.reading.reading).not.toBeNull();
      return result.current.words.gone;
    };
    expect(await gone()).toBe("deleted");
    expect(await gone({ content_unavailable: true })).toBe("unreadable");
  });

  it.each([
    [404, "missing"],
    [500, "failed"],
  ])("on %s are %s", async (statusCode, status) => {
    http.get.mockRejectedValue({ statusCode });
    const result = mount();
    await waitFor(() => expect(result.current.words.status).toBe(status));
  });

  it("are not asked for while the unit is a session", () => {
    mount({ enabled: false });
    expect(http.get).not.toHaveBeenCalled();
  });
});
