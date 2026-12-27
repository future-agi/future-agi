import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const told = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("notistack", () => ({ enqueueSnackbar: told }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template) => template,
}));

import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import { readingOf } from "../../useSessionReading";
import useVerdicts from "../useVerdicts";
import { RIGHT, WRONG } from "../verdictModel";
import { found, refund } from "./conversations";

const P = "p1";
const T = "t1";
const READ_AT = found().read_at;
const row = (word, extra = {}) => ({
  verdict: "right",
  nothing_broke: false,
  turn: null,
  by: { id: "me", name: "Me" },
  mine: true,
  at: "2026-12-26T14:02:00Z",
  ...word,
  ...extra,
});
const asha = (word) =>
  row(word, { by: { id: "a", name: "Asha" }, mine: false });
const talk = (id, verdicts = []) => ({ ...refund(), unit_id: id, verdicts });

// A server that keeps each person's word, and answers when it is told to.
function server({ others = {} } = {}) {
  const kept = new Map();
  const open = [];
  const answerOf = (id) => ({
    data: {
      result: {
        unit_id: id,
        lens: "want",
        read_at: READ_AT,
        verdicts: [kept.get(id), others[id]].filter(Boolean),
      },
    },
  });
  http.get.mockImplementation((_, { params }) =>
    Promise.resolve(answerOf(params.unit_id)),
  );
  http.post.mockImplementation(
    (_, body) =>
      new Promise((resolve, reject) => {
        open.push({
          body,
          ok: () => {
            if (body.verdict) kept.set(body.unit_id, row(body));
            else kept.delete(body.unit_id);
            resolve(answerOf(body.unit_id));
          },
          fail: reject,
        });
      }),
  );
  return open;
}

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const mount = (id, data = talk(id), props = {}) =>
  renderHook(
    (now) => ({
      verdict: useVerdicts({
        projectId: P,
        topicId: T,
        reading: readingOf(now.data),
        at: Date.now(),
        ...props,
      }),
    }),
    { wrapper, initialProps: { id, data } },
  );
const words = (hook) =>
  hook.result.current.verdict.list.map((one) => [one.verdict, one.mine]);
const lists = () => topicsKeys.sessions(P, T, { kind: "ids" });

beforeEach(() => {
  client = new QueryClient();
});
afterEach(() => {
  vi.useRealTimers();
  client.clear();
  vi.clearAllMocks();
});

describe("a person's word on a reading", () => {
  it("comes with the conversation, and is not asked for again", () => {
    server();
    const hook = mount("one", talk("one", [asha({ verdict: "wrong" })]));
    expect(words(hook)).toEqual([["wrong", false]]);
    expect(hook.result.current.verdict.mine).toBeNull();
    expect(http.get).not.toHaveBeenCalled();
  });

  it("stands at once and is kept with the reading it is of", async () => {
    const open = server();
    const hook = mount("one", talk("one", [asha({ verdict: "wrong" })]));
    act(() => hook.result.current.verdict.say(RIGHT));
    expect(words(hook)).toEqual([
      ["right", true],
      ["wrong", false],
    ]);
    await waitFor(() => expect(open).toHaveLength(1));
    expect(open[0].body).toEqual({
      project_id: P,
      unit_id: "one",
      lens: "want",
      read_at: READ_AT,
      verdict: "right",
      nothing_broke: false,
      turn: null,
    });
    await act(async () => open[0].ok());
    // From now on it is the server's word.
    await waitFor(() =>
      expect(hook.result.current.verdict.mine.by).toEqual({
        id: "me",
        name: "Me",
      }),
    );
    expect(told).not.toHaveBeenCalled();
  });

  it("is not lost when one goes on to the next conversation at once", async () => {
    const open = server();
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(RIGHT));
    // J, before anything was sent or answered, and one says it there as well.
    hook.rerender({ id: "two", data: null });
    expect(words(hook)).toEqual([]);
    hook.rerender({ id: "two", data: talk("two") });
    act(() => hook.result.current.verdict.say(WRONG));
    await waitFor(() => expect(open).toHaveLength(2));
    expect(open.map(({ body }) => [body.unit_id, body.verdict])).toEqual([
      ["one", "right"],
      ["two", "wrong"],
    ]);
    await act(async () => open.forEach((one) => one.ok()));
    hook.rerender({ id: "one", data: talk("one") });
    expect(words(hook)).toEqual([["right", true]]);
  });

  it("is kept although the drawer closes", async () => {
    const open = server();
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(RIGHT));
    hook.unmount();
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () => open[0].ok());
    const again = mount("one");
    expect(words(again)).toEqual([["right", true]]);
  });

  it("sends only the last of what one pressed in a hurry", async () => {
    const open = server();
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(RIGHT));
    act(() => hook.result.current.verdict.say(null));
    act(() => hook.result.current.verdict.say(WRONG));
    act(() => hook.result.current.verdict.say({ ...WRONG, turn: 2 }));
    expect(hook.result.current.verdict.mine.turn).toBe(2);
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () => open[0].ok());
    await waitFor(() => expect(open).toHaveLength(2));
    // What is on its way stands until its own answer.
    expect(hook.result.current.verdict.mine.turn).toBe(2);
    expect(open[1].body).toMatchObject({ verdict: "wrong", turn: 2 });
    await act(async () => open[1].ok());
    expect(open).toHaveLength(2);
    expect(hook.result.current.verdict.mine).toMatchObject({ turn: 2 });
  });
});

describe("a word that can't be kept", () => {
  it("is taken off again, and one is told by the conversation's name", async () => {
    const open = server();
    const hook = mount("one", talk("one", [asha({ verdict: "wrong" })]));
    act(() => hook.result.current.verdict.say(RIGHT));
    hook.rerender({ id: "two", data: talk("two") });
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () =>
      open[0].fail({ statusCode: 403, message: "You can only read here." }),
    );
    expect(open).toHaveLength(1);
    expect(told).toHaveBeenCalledTimes(1);
    expect(told).toHaveBeenCalledWith(
      "Not saved: what you said of “Refund claimed too early”. You can only read here.",
      { variant: "error" },
    );
    hook.rerender({
      id: "one",
      data: talk("one", [asha({ verdict: "wrong" })]),
    });
    expect(words(hook)).toEqual([["wrong", false]]);
  });

  it("is tried again when the connection fails, and then told of", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const open = server();
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(RIGHT));
    for (let n = 1; n <= 3; n += 1) {
      await waitFor(() => expect(open).toHaveLength(n));
      expect(words(hook)).toEqual([["right", true]]);
      await act(async () => {
        open[n - 1].fail(new Error("Network Error"));
        await vi.advanceTimersByTimeAsync(5000);
      });
    }
    expect(told).toHaveBeenCalledWith(
      expect.stringMatching(/Check your connection and try again\.$/),
      { variant: "error" },
    );
    expect(open).toHaveLength(3);
    expect(words(hook)).toEqual([]);
  });

  it("asks for the conversation again when it was read again meanwhile", async () => {
    const open = server();
    const hook = mount("one");
    const key = topicsKeys.transcript(P, "one", "want");
    client.setQueryData(key, talk("one"));
    act(() => hook.result.current.verdict.say(RIGHT));
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () =>
      open[0].fail({ statusCode: 409, code: "reading_changed", message: "…" }),
    );
    expect(client.getQueryState(key).isInvalidated).toBe(true);
  });
});

describe("two people at once", () => {
  it("each see the other's word, the newest first", async () => {
    const open = server({ others: { one: asha({ verdict: "wrong" }) } });
    // Asha said it after this page was opened.
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(RIGHT));
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () => open[0].ok());
    await waitFor(() =>
      expect(words(hook)).toEqual([
        ["right", true],
        ["wrong", false],
      ]),
    );
  });

  it("hear of each other while the conversation stays open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server({ others: { one: asha({ verdict: "wrong" }) } });
    const hook = mount("one");
    expect(words(hook)).toEqual([]);
    await act(async () => vi.advanceTimersByTimeAsync(31_000));
    expect(words(hook)).toEqual([["wrong", false]]);
  });

  it("say nothing of a reading that is not the one on the screen", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    server({ others: { one: asha({ verdict: "wrong" }) } });
    http.get.mockResolvedValue({
      data: {
        result: {
          unit_id: "one",
          lens: "want",
          read_at: "2027-01-01T00:00:00Z",
          verdicts: [asha({ verdict: "wrong" })],
        },
      },
    });
    const hook = mount("one", talk("one", [row({})]));
    await act(async () => vi.advanceTimersByTimeAsync(31_000));
    expect(words(hook)).toEqual([]);
  });
});

describe("the lists of the topic", () => {
  const listed = (ids, checked) => ({
    total: ids.length,
    rows: [],
    ids,
    checked,
  });
  const rows = { kind: "all", page_size: 20 };

  it("count the word and show it, without being read again", async () => {
    const open = server();
    const other = topicsKeys.sessions(P, "t2", { kind: "ids" });
    const cards = topicsKeys.sessions(P, T, rows);
    client.setQueryData(
      lists(),
      listed(["one", "two"], { total: 1, right: 1 }),
    );
    client.setQueryData(other, listed(["one"], { total: 0, right: 0 }));
    client.setQueryData(cards, {
      total: 2,
      rows: ["one", "two"].map((id) => ({
        unit_id: id,
        diagnosis: found({ verdict: null }),
      })),
    });
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(WRONG));
    // Before the server has answered.
    expect(client.getQueryData(lists()).checked).toEqual({
      total: 2,
      right: 1,
    });
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () => open[0].ok());
    expect(client.getQueryData(lists()).checked).toEqual({
      total: 2,
      right: 1,
    });
    const [one, two] = client.getQueryData(cards).rows;
    expect(one.diagnosis.verdict).toMatchObject({
      verdict: "wrong",
      mine: true,
    });
    expect(two.diagnosis.verdict).toBeNull();
    // Another topic is of another grouping: its words are others.
    expect(client.getQueryData(other).checked.total).toBe(0);

    act(() => hook.result.current.verdict.say(null));
    await waitFor(() => expect(open).toHaveLength(2));
    await act(async () => open[1].ok());
    expect(client.getQueryData(lists()).checked).toEqual({
      total: 1,
      right: 1,
    });
    expect(client.getQueryData(cards).rows[0].diagnosis.verdict).toBeNull();
    expect(http.get).not.toHaveBeenCalled();
  });

  it("take a word back that could not be kept", async () => {
    const open = server();
    client.setQueryData(lists(), listed(["one"], { total: 0, right: 0 }));
    const hook = mount("one");
    act(() => hook.result.current.verdict.say(RIGHT));
    expect(client.getQueryData(lists()).checked.total).toBe(1);
    await waitFor(() => expect(open).toHaveLength(1));
    await act(async () => open[0].fail({ statusCode: 403, message: "No." }));
    expect(client.getQueryData(lists()).checked.total).toBe(0);
  });
});

describe("a conversation nobody read", () => {
  it("has nothing to say of", () => {
    server();
    const data = { ...talk("one"), diagnosis: found({ by_model: false }) };
    [mount("one", data), mount("one", null)].forEach((hook) => {
      expect(words(hook)).toEqual([]);
      act(() => hook.result.current.verdict.say(RIGHT));
      expect(words(hook)).toEqual([]);
    });
    expect(http.get).not.toHaveBeenCalled();
    expect(http.post).not.toHaveBeenCalled();
  });
});

describe("the turn a person names", () => {
  const traces = (all) =>
    http.get.mockImplementation((_, { params }) =>
      Promise.resolve({
        data: {
          result: {
            ...talk(params.unit_id),
            exchanges: all.map((trace, k) => ({
              turn: k + 1,
              trace_id: trace,
            })),
          },
        },
      }),
    );

  it("is kept by the number the reading gives it, not the screen's", async () => {
    server();
    const hook = mount("one");
    const { turnOf } = hook.result.current.verdict;
    // One it names itself is known.
    expect(await turnOf("t-2")).toBe(2);
    expect(http.get).not.toHaveBeenCalled();
    // The reading left the first trace out: what is turn 4 to the eye is its
    // third.
    traces(["t-1", "t-2", "t-4"]);
    expect(await turnOf("t-4")).toBe(3);
    expect(http.get.mock.calls[0][1].params).toMatchObject({
      words: false,
      all_traces: true,
    });
    expect(await turnOf("t-9")).toBeNull();
  });

  it("is asked for where it stands once somebody else named another one", async () => {
    server({ others: { one: asha({ verdict: "wrong", turn: 7 }) } });
    const key = [...topicsKeys.transcript(P, "one", "want"), "reading"];
    client.setQueryData(key, talk("one"));
    mount("one", talk("one", [asha({ verdict: "wrong", turn: 7 })]));
    await waitFor(() =>
      expect(client.getQueryState(key).isInvalidated).toBe(true),
    );
  });
});
