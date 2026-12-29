import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn() }));
const gate = vi.hoisted(() => ({ asked: vi.fn(), answer: null }));
const place = vi.hoisted(() => ({ preloadReading: vi.fn() }));
vi.mock("../ReadingPlace", () => place);
vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template) => template,
}));
vi.mock("src/sections/topics/explore/observe/useTopicsReadable", () => ({
  useTopicsReadable: (projectId, { enabled }) => {
    gate.asked(projectId, enabled);
    return enabled ? gate.answer : { readable: false, asking: false };
  },
}));

import { tracesQuery } from "src/sections/topics/explore/api/topicSessionsApi";
import {
  answer,
  found,
  refund,
  said,
  talkOf,
} from "../reading/__tests__/conversations";
import { readingOver } from "../reading/readingModel";
import useSessionReading, {
  breakOf,
  brokeTraceOf,
  isLaid,
  knowsBreak,
  readingOfRow,
  useReadingAhead,
} from "../useSessionReading";

const ID = refund().unit_id;
const OPEN = { readable: true, asking: false, unit: "sessions" };
const replies = (data) =>
  http.get.mockResolvedValue({ data: { result: data } });

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const mount = (props) =>
  renderHook((now) => useSessionReading({ projectId: "p1", id: ID, ...now }), {
    wrapper,
    initialProps: props,
  });
const row = (extra = {}) => ({
  unit_id: ID,
  outcome: "unresolved",
  chips: [],
  diagnosis: found(),
  ...extra,
});
const TOPIC = { id: "t1", name: "Refund status", lens: "short" };

beforeEach(() => {
  vi.clearAllMocks();
  gate.answer = OPEN;
  client = new QueryClient();
  replies(refund());
});

describe("in Observe", () => {
  it("asks for nothing before the first words are there, then once", async () => {
    const hook = mount({ after: false });
    // Whether there may be one is known by then, and what draws it is there.
    expect(gate.asked).toHaveBeenLastCalledWith("p1", true);
    expect(place.preloadReading).toHaveBeenCalledTimes(1);
    expect(http.get).not.toHaveBeenCalled();
    expect(hook.result.current).toMatchObject({
      reading: null,
      waiting: false,
      may: false,
    });
    hook.rerender({ after: true });
    expect(hook.result.current.waiting).toBe(true);
    await waitFor(() => expect(hook.result.current.reading).not.toBeNull());
    expect(hook.result.current.waiting).toBe(false);
    expect(hook.result.current.reading).toMatchObject({
      unitId: ID,
      lens: "want",
      outcome: "unresolved",
      topic: { id: "t1" },
      named: [
        { turn: 1, traceId: "t-1" },
        { turn: 2, traceId: "t-2" },
      ],
    });
    expect(http.get).toHaveBeenCalledTimes(1);
    expect(http.get.mock.calls[0][1].params).toMatchObject({ words: false });
  });

  it("asks beside the words where the opener knows that it was read, as the map does", async () => {
    const hook = mount({ after: false, awaits: true });
    expect(hook.result.current.waiting).toBe(true);
    expect(http.get).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(hook.result.current.reading).not.toBeNull());
  });

  it("has one that was read before from the first paint, also some minutes later", async () => {
    // As the app keeps what nobody shows any more.
    client = new QueryClient({
      defaultOptions: { queries: { gcTime: 60_000 } },
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const hook = mount({ after: true });
      await waitFor(() => expect(hook.result.current.reading).not.toBeNull());
      hook.unmount();
      await act(() => vi.advanceTimersByTimeAsync(5 * 60_000));
      const again = mount({ after: false });
      expect(again.result.current).toMatchObject({
        reading: { unitId: ID },
        waiting: false,
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("has the next one's as soon as somebody goes on to it", async () => {
    const ahead = renderHook(
      (now) => useReadingAhead({ projectId: "p1", id: ID, ...now }),
      { wrapper, initialProps: { enabled: false } },
    );
    expect(http.get).not.toHaveBeenCalled();
    ahead.rerender({ enabled: true });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(http.get).toHaveBeenCalledTimes(1);
    expect(mount({ after: false }).result.current).toMatchObject({
      reading: { unitId: ID },
      waiting: false,
    });
    // And not asked for once more.
    expect(http.get).toHaveBeenCalledTimes(1);
  });

  it("asks for none where somebody switched it off, and knows whether there may be one", () => {
    const off = { wanted: false, known: row(), topic: TOPIC };
    const hook = mount({ ...off, after: true });
    expect(hook.result.current).toMatchObject({
      reading: null,
      waiting: false,
      may: true,
    });
    gate.answer = { ...OPEN, readable: false };
    hook.rerender({ ...off, after: true });
    expect(hook.result.current.may).toBe(false);
    expect(http.get).not.toHaveBeenCalled();
  });

  it.each([
    ["who may not see Topics", { readable: false, asking: false }],
    [
      "of a project read by traces",
      { readable: true, asking: false, unit: "traces" },
    ],
  ])("asks nothing for one %s", (_, answer) => {
    gate.answer = answer;
    const hook = mount({ after: true });
    expect(http.get).not.toHaveBeenCalled();
    expect(hook.result.current).toMatchObject({
      reading: null,
      waiting: false,
    });
  });

  it("is waiting while it is not known whether there may be one", () => {
    gate.answer = { readable: false, asking: true, unit: "sessions" };
    expect(mount({ after: true }).result.current.waiting).toBe(true);
  });

  it.each([
    [402, "the plan has no Topics"],
    [404, "the session was never read"],
    [500, "the server failed"],
  ])("has none, and says nothing, on %s: %s", async (statusCode) => {
    client = new QueryClient({
      defaultOptions: { queries: { retryDelay: 0 } },
    });
    http.get.mockRejectedValue({ statusCode });
    const hook = mount({ after: true });
    await waitFor(() => expect(hook.result.current.waiting).toBe(false));
    expect(hook.result.current.reading).toBeNull();
    expect(http.get.mock.calls[0][1]).toMatchObject({
      upgradeRefusalHandled: true,
    });
  });

  it("has none where no model read the session", async () => {
    replies(refund({ diagnosis: found({ by_model: false }) }));
    const hook = mount({ after: true });
    await waitFor(() => expect(hook.result.current.waiting).toBe(false));
    expect(hook.result.current.reading).toBeNull();
  });
});

describe("from a topic", () => {
  it("has what the topic's row knows at once, and the rest asked for with the words", async () => {
    let send;
    http.get.mockReturnValue(
      new Promise((resolve) => {
        send = () => resolve({ data: { result: refund() } });
      }),
    );
    const hook = mount({ known: row(), topic: TOPIC });
    expect(hook.result.current).toMatchObject({
      waiting: true,
      reading: { partial: true, named: [], lens: "short", topic: TOPIC },
    });
    expect(http.get.mock.calls[0][1].params.lens).toBe("short");
    await act(async () => send());
    await waitFor(() =>
      expect(hook.result.current.reading.partial).toBeUndefined(),
    );
    expect(hook.result.current.reading.named).toHaveLength(2);
  });

  it("asks at once also where its row is not there yet, as from a link", () => {
    mount({ topic: TOPIC });
    expect(http.get).toHaveBeenCalledTimes(1);
  });

  it("takes no row of another session", () => {
    gate.answer = { readable: false, asking: false };
    const hook = mount({ known: row({ unit_id: "other" }), topic: TOPIC });
    expect(hook.result.current.reading).toBeNull();
  });

  it("drops the row's words once the session is gone", async () => {
    http.get.mockRejectedValue({ statusCode: 404 });
    const hook = mount({ known: row(), topic: TOPIC });
    expect(hook.result.current.reading).not.toBeNull();
    await waitFor(() => expect(hook.result.current.reading).toBeNull());
  });

  it("keeps the row's words where the request failed otherwise", async () => {
    http.get.mockRejectedValue({ statusCode: 403 });
    const hook = mount({ known: row(), topic: TOPIC });
    await waitFor(() => expect(hook.result.current.waiting).toBe(false));
    expect(hook.result.current.reading).toMatchObject({ partial: true });
  });
});

describe("where a session opened from its topic begins", () => {
  const begins = (data, laid = {}) => {
    const { exchanges, reading } = talkOf(data);
    return breakOf({ exchanges, reading, ...laid });
  };
  const broke = (diagnosis) => refund({ diagnosis: found(diagnosis) });

  it("is the trace that broke, before the reading is laid over the words", () => {
    expect(begins(broke({ broke_turn: 2 }))).toBe(1);
    expect(begins(broke({ broke_turn: null }))).toBeNull();
    expect(begins(broke({ broke_turn: 9 }))).toBeNull();
    expect(begins(broke({ failure_present: false }))).toBeNull();
    // Its row in the topic's list does not know the traces.
    const { exchanges } = talkOf(refund());
    const reading = readingOfRow(row(), TOPIC);
    expect(breakOf({ exchanges, reading })).toBeNull();
    expect(breakOf({ exchanges, reading: null })).toBeNull();
  });

  it("is known by its trace while its turn is not loaded", () => {
    const { exchanges, reading } = talkOf(broke({ broke_turn: 2 }));
    expect(breakOf({ exchanges: exchanges.slice(0, 1), reading })).toBeNull();
    expect(brokeTraceOf(reading)).toBe("t-2");
    expect(brokeTraceOf(null)).toBeNull();
  });

  it("is what was laid over them, once it is of these turns", () => {
    const { exchanges, reading } = talkOf(broke({ broke_turn: 2 }));
    // The reading came before the words: it was laid over none of them.
    const early = readingOver([], reading);
    expect(isLaid(early, exchanges)).toBe(false);
    expect(breakOf({ exchanges, reading, over: early })).toBe(1);
    const over = readingOver(exchanges, reading);
    expect(isLaid(over, exchanges)).toBe(true);
    expect(breakOf({ exchanges, reading: null, over })).toBe(1);
  });

  it("is waited for while its row alone can't tell where it broke", () => {
    const { exchanges, reading } = talkOf(broke({ broke_turn: 2 }));
    const knows = (extra, waiting) => {
      const quotes = [{ text: "It is not on my card", turn: 2 }];
      const known = { ...row({ diagnosis: found({ quotes, ...extra }) }) };
      const over = readingOver(exchanges, readingOfRow(known, TOPIC));
      return knowsBreak({ exchanges, over, waiting });
    };
    expect(knows({ broke_turn: 2 }, true)).toBe(false);
    // Nothing more is on its way: it opens at its beginning.
    expect(knows({ broke_turn: 2 }, false)).toBe(true);
    expect(knows({ failure_present: false }, true)).toBe(true);
    // The words of the reply that broke tell it.
    const quotes = [{ text: "Yes, it is done.", turn: 2 }];
    expect(knows({ broke_turn: 2, quotes }, true)).toBe(true);
    // What the row's words left open the answer says.
    const over = readingOver(
      exchanges,
      readingOfRow(
        row({ diagnosis: found({ broke_turn: 2, quotes: [] }) }),
        TOPIC,
      ),
    );
    expect(over.broke).toBeNull();
    expect(breakOf({ exchanges, reading, over })).toBe(1);
  });

  it("is told by the quotes alone of a recorded call, which is one trace", () => {
    const call = answer(
      [
        said(1, "user", "Hello"),
        said(1, "agent", "Hi, who is calling?"),
        said(1, "user", "Ana"),
        said(1, "agent", "Your refund is done."),
      ],
      { diagnosis: found() },
    );
    expect(begins(call)).toBeNull();
    const { exchanges, reading } = talkOf(call);
    const over = readingOver(exchanges, reading);
    expect(breakOf({ exchanges, reading, over })).toBe(1);
  });
});

it("knows every trace by its number once somebody asked for them", async () => {
  const hook = mount({ after: true });
  await waitFor(() => expect(hook.result.current.reading).not.toBeNull());
  act(() =>
    client.setQueryData(
      tracesQuery("p1", ID).queryKey,
      ["t-1", "t-2", "t-9"].map((id, k) => ({ turn: k + 1, trace_id: id })),
    ),
  );
  await waitFor(() =>
    expect(hook.result.current.reading.named.at(-1)).toMatchObject({
      turn: 3,
      traceId: "t-9",
    }),
  );
});
