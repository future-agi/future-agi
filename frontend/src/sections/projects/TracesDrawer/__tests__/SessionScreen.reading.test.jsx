/* eslint-disable react/prop-types -- a list that stands in for the page's */
import React, { useEffect, useRef, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  beside,
  holdMoments,
  label,
  LIST,
  page,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsSession,
  showsTurns,
  TRACE,
  traceRows,
} from "./session.fixture";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { answer, found, said } from "../reading/__tests__/conversations";
import {
  resetTopicLookups,
  useTopicLookupStore,
} from "src/sections/topics/explore/observe/observeTopicColumn";
import { useScreenChoices } from "../screenChoices";
import TracesDrawer from "../TracesDrawer";
import { useTraceDrawerStore } from "../useTraceDrawerStore";

// The whole screen with a reading: when it is asked for, where it stands, and
// what it means for the words. Whether this person may see Topics is settled
// by a gate with tests of its own.

const gate = vi.hoisted(() => ({ answer: null }));
vi.mock("src/sections/topics/explore/observe/useTopicsReadable", () => ({
  useTopicsReadable: (projectId, { enabled }) =>
    enabled
      ? gate.answer
      : { readable: false, asking: false, unit: "sessions" },
}));

vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));

const A = SESSION(1);
const B = SESSION(2);
const OPEN = { readable: true, asking: false, unit: "sessions" };
const SHUT = { readable: false, asking: false, unit: "sessions" };
const TOPIC = { id: "t1", name: "Refund status", lens: "want", href: "/t" };
const BROKEN = "Good news! Your refund is done. Anything else?";

// A session of `n` traces whose reply in trace `at` broke. The other replies
// are long enough to be folded: a short one always stands there whole.
const rows = (n, at, more = {}) =>
  traceRows(n, (k) =>
    k + 1 === at
      ? { output: BROKEN, ...more }
      : {
          output: `Reply ${k + 1}. ${"It says a good deal more. ".repeat(20)}`,
        },
  );
const diagnosis = (n, at) =>
  found({
    broke_turn: at,
    quotes: [{ text: "Your refund is done.", turn: at }],
    metrics: { ...found().metrics, turns: n },
  });
/** What the server says a model read of it, without the words. */
const read = (id, n, at, extra = {}) =>
  answer([said(at, "agent", BROKEN)], {
    unit_id: id,
    turns: [],
    diagnosis: diagnosis(n, at),
    exchanges: [
      {
        turn: at,
        started_at: "2026-12-01T10:00:00Z",
        latency_ms: 1200,
        trace_id: TRACE(at),
        trace_url: `/dashboard/observe/p1/trace/${TRACE(at)}`,
      },
    ],
    ...extra,
  });
const known = (id, n, at) => ({
  unit_id: id,
  outcome: "unresolved",
  started_at: "2026-12-01T10:00:00Z",
  user_id: "user-42",
  chips: [],
  diagnosis: diagnosis(n, at),
});

const isReading = ({ path }) => path.includes("/topics/transcript/");
/** The server of the fixture, which also knows what was read. `later` holds by
 * session what its reading waits for. */
const serveRead = (sessions, readings, more = {}) => {
  const server = Object.assign(serve({ sessions, ...more }), { later: {} });
  const others = axios.defaults.adapter;
  axios.defaults.adapter = async (config) => {
    const path = String(config.url).split("?")[0];
    if (!isReading({ path })) return others(config);
    server.asked.push({ method: config.method, path, params: config.params });
    await server.gate;
    await server.later[config.params.unit_id];
    const result = readings[config.params.unit_id];
    const reply = {
      status: result ? 200 : 404,
      data: { status: Boolean(result), result: result ?? "Not found" },
      headers: {},
      config,
      request: {},
    };
    if (result) return reply;
    throw Object.assign(new Error("Request failed with 404"), {
      isAxiosError: true,
      config,
      response: reply,
    });
  };
  return server;
};
const readings = (server) => server.asked.filter(isReading);

const drawer = (props = {}) => (
  <TracesDrawer
    open
    onClose={vi.fn()}
    projectId={PROJECT}
    rowData={{ session_id: A }}
    {...props}
  />
);
const claim = () =>
  screen.findByRole("heading", { name: "Refund claimed too early" });
const here = (n) => document.querySelector(`#turn-${n} .here`);
const soon = (ms = 60) =>
  act(
    () =>
      new Promise((resolve) => {
        setTimeout(resolve, ms);
      }),
  );

const wide = window.innerWidth;
beforeEach(() => {
  resetApp();
  resetTopicLookups();
  gate.answer = OPEN;
  window.innerWidth = 1440;
  useScreenChoices.setState({
    width: null,
    figure: null,
    annotating: false,
    reading: true,
  });
  useTraceDrawerStore.setState({ viewType: "markdown" });
});
afterEach(() => {
  window.innerWidth = wide;
  vi.restoreAllMocks();
});

describe("A session that was read, opened in Observe", () => {
  it("is shown first, then the claim, and in the words where it broke", async () => {
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    const letGo = server.hold(page(0));
    render(drawer({ navigationContext: LIST }));
    await soon();
    expect(readings(server)).toEqual([]);
    await letGo();
    await showsTurns([1, 2, 3]);
    expect(await claim()).toBeVisible();
    await waitFor(() => expect(here(2)).toHaveTextContent("Broke here"));
    expect(
      screen.getByRole("button", { name: "Broke in turn 2" }),
    ).toBeVisible();
    // The words it quotes, whole, also where a word of them is a link too.
    const quoted = [...document.querySelectorAll("#turn-2 .q.red")];
    expect(quoted.map((one) => one.textContent).join("")).toContain(
      "Your refund is done.",
    );
    expect(readings(server)).toHaveLength(1);
    expect(readings(server)[0].params).toMatchObject({
      unit_id: A,
      words: false,
    });
    // It opened at its beginning, every reply open, and stays so.
    expect(document.querySelectorAll(".reply.open")).toHaveLength(3);
    fireEvent.keyDown(screen.getByTestId("session-screen"), { key: "?" });
    expect(
      screen.getByRole("dialog", { name: "Keyboard shortcuts" }),
    ).toHaveTextContent("In the AI's reading: right, wrong");
  });

  it("comes beside the tabs in one column whose bar has the facts, and takes no room from them", async () => {
    window.innerWidth = 820;
    serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    render(drawer({ navigationContext: LIST }));
    const line = await screen.findByRole("button", {
      name: "Refund claimed too early",
    });
    // What would push the tabs up by its height is hidden by the screen's own
    // rule, which weighs more than the one that gives it a height (jsdom weighs
    // none, so the rule itself is looked for).
    const room = document.querySelector(".barroom");
    const hides = [...document.styleSheets]
      .flatMap((sheet) => [...sheet.cssRules])
      .filter(
        (rule) =>
          rule.style?.display === "none" && room.matches(rule.selectorText),
      );
    expect(hides).toHaveLength(1);
    const bar = line.closest(".stuck");
    expect(getComputedStyle(bar).justifyContent).toBe("flex-end");
    expect(screen.getByRole("tab", { name: "Evals" })).toBeVisible();
    // Once one scrolls it is the bar over the words.
    const sheet = document.querySelector(".sheet");
    sheet.scrollTop = 200;
    fireEvent.scroll(sheet);
    expect(getComputedStyle(bar).justifyContent).not.toBe("flex-end");
    sheet.scrollTop = 0;
    fireEvent.scroll(sheet);
    expect(getComputedStyle(bar).justifyContent).toBe("flex-end");
  });

  it("asks for no reading without Topics, and holds no place for one", async () => {
    gate.answer = SHUT;
    const server = serveRead({ [A]: rows(1, 1) }, { [A]: read(A, 1, 1) });
    render(drawer({ navigationContext: LIST }));
    await showsTurns([1]);
    await soon(120);
    expect(readings(server)).toEqual([]);
    expect(screen.queryByTestId("reading-held")).toBeNull();
    expect(document.querySelector(".claimed, .here")).toBeNull();
    // One trace leaves the column to the facts.
    expect(screen.getByRole("heading", { name: "Details" })).toBeVisible();
    // Nor does the list of the keys name one.
    fireEvent.keyDown(screen.getByTestId("session-screen"), { key: "?" });
    const keys = screen.getByRole("dialog", { name: "Keyboard shortcuts" });
    expect(keys).toHaveTextContent("Annotate");
    expect(keys).not.toHaveTextContent("AI");
  });

  it("names the evals of the session, which are read for it alone", async () => {
    const passed = {
      id: "e1",
      eval_name: "Tone",
      result: "Passed",
      score: null,
      status: "completed",
      detail: { output_bool: 1 },
      created_at: "2026-12-01T10:00:00Z",
    };
    const more = { evals: [passed] };
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) }, more);
    const view = render(drawer());
    expect(await claim()).toBeVisible();
    await waitFor(() =>
      expect(document.querySelector(".claimed")).toHaveTextContent(
        "1 eval of the whole session passed.",
      ),
    );
    expect(server.evalsAsked()).toBe(1);
    view.unmount();

    // Without a reading the number in the tab is enough.
    const other = serveRead({ [B]: rows(3, 2) }, {}, more);
    render(drawer({ rowData: { session_id: B } }));
    await showsTurns([1, 2, 3]);
    expect(screen.getByTestId("session-evals-count")).toHaveTextContent("1");
    await waitFor(() => expect(readings(other)).toHaveLength(1));
    await soon();
    expect(other.evalsAsked()).toBe(0);
  });

  it("says nothing of evals until the session's results are read, at once with it", async () => {
    const whole = {
      id: "e1",
      eval_name: "Refund policy",
      result: "Failed",
      score: null,
      status: "completed",
      detail: { output_bool: 0 },
      created_at: "2026-12-01T10:00:00Z",
    };
    // An eval of the very turn that broke passed.
    const talk = rows(3, 2, {
      evals_metrics: { a: { name: "Tone", score: 100 } },
    });
    const server = serveRead(
      { [A]: talk, [B]: rows(2, 1) },
      { [A]: read(A, 3, 2) },
      { evals: [whole] },
    );
    const letGo = server.hold(({ path }) => path.endsWith("/eval_logs/"));
    // The way to the next session is not known yet.
    server.hold(beside);
    holdMoments();
    render(drawer({ navigationContext: LIST }));
    expect(await claim()).toBeVisible();
    await waitFor(() => expect(server.evalsAsked()).toBe(1));
    // What stands around the words is not asked for yet.
    expect(app.comments.counts).toBe(false);
    await soon();
    const claimed = () => document.querySelector(".claimed");
    expect(claimed()).not.toHaveTextContent(/No eval failed it|Evals|passed/);
    await letGo();
    await waitFor(() =>
      expect(claimed()).toHaveTextContent(
        "Refund policy failed. 1 passed, in turn 2.",
      ),
    );
    expect(claimed()).not.toHaveTextContent("No eval failed it");
    expect(server.evalsAsked()).toBe(1);
  });

  it("says nothing of evals where they could not be counted, and reads them for nobody", async () => {
    const talk = rows(3, 2, {
      evals_metrics: { a: { name: "Tone", score: 100 } },
    });
    const server = serveRead(
      { [A]: { rows: talk, total_evals: null } },
      { [A]: read(A, 3, 2) },
    );
    render(drawer());
    expect(await claim()).toBeVisible();
    await waitFor(() => expect(app.comments.counts).toBe(true));
    await soon();
    expect(document.querySelector(".claimed")).not.toHaveTextContent(
      "No eval failed it",
    );
    expect(server.evalsAsked()).toBe(0);
    // Read for their tab they are known, and there are none.
    fireEvent.pointerEnter(screen.getByRole("tab", { name: /^Evals/ }));
    await waitFor(() =>
      expect(document.querySelector(".claimed")).toHaveTextContent(
        "1 passed, in turn 2. No eval failed it.",
      ),
    );
  });

  describe("says that no eval failed it only where every one there is has said so", () => {
    const Tone = (score) => ({
      evals_metrics: { a: { name: "Tone", score } },
    });
    const result = (n, over) => ({
      id: `e${n}`,
      eval_name: `Eval ${n}`,
      result: "Passed",
      score: 1,
      status: "success",
      detail: { output_bool: 1 },
      created_at: "2026-12-01T10:00:00Z",
      ...over,
    });
    const claimed = () => document.querySelector(".claimed");
    const shows = async (session, evals, more) => {
      const server = serveRead(
        { [A]: session },
        { [A]: read(A, session.length ?? session.rows.length, 2) },
        { evals },
      );
      more?.(server);
      render(drawer());
      expect(await claim()).toBeVisible();
      return server;
    };

    it.each(["pending", "running"])("not while one is %s", async (status) => {
      const runs = { result: "", score: null, detail: {}, status };
      await shows(rows(3, 2), [result(1), result(2, runs)]);
      await waitFor(() =>
        expect(claimed()).toHaveTextContent(
          "1 eval of the whole session passed.",
        ),
      );
      expect(claimed()).not.toHaveTextContent("No eval failed it");
    });

    it("not while turns are left that were not loaded", async () => {
      const twelve = rows(12, 2, Tone(100));
      Object.assign(twelve[11], Tone(0));
      const server = await shows(twelve, []);
      await waitFor(() =>
        expect(claimed()).toHaveTextContent("1 passed, in turn 2."),
      );
      expect(claimed()).not.toHaveTextContent("No eval failed it");
      expect(server.words()).toEqual(["page 0 of 0"]);
    });

    it("and once all of them passed", async () => {
      await shows(rows(3, 2, Tone(100)), [result(1)]);
      await waitFor(() =>
        expect(claimed()).toHaveTextContent(
          "1 passed, in turn 2. 1 eval of the whole session passed. No eval failed it.",
        ),
      );
    });

    it.each([
      ["could not be counted", null, () => {}],
      [
        "could not be read",
        1,
        (server) => server.refuse(({ path }) => path.endsWith("/eval_logs/")),
      ],
    ])(
      "and names the turn's that failed also where those of the session %s",
      async (_name, total_evals, more) => {
        const session = { rows: rows(3, 2, Tone(0)), total_evals };
        await shows(session, [result(1)], more);
        await waitFor(() =>
          expect(claimed()).toHaveTextContent("Tone failed."),
        );
      },
    );
  });

  it("holds the place from the first paint only where the opener knows of one", async () => {
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    const letGo = server.hold(page(0));
    const view = render(drawer({ awaitsReading: true }));
    expect(screen.getByTestId("reading-held")).toBeInTheDocument();
    view.unmount();
    render(drawer());
    expect(screen.queryByTestId("reading-held")).toBeNull();
    await letGo();
    expect(await claim()).toBeVisible();
    expect(screen.queryByTestId("reading-held")).toBeNull();
  });

  it("holds it also where the list it was opened from has its topics", async () => {
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    const letGo = server.hold(page(0));
    useTopicLookupStore.setState({
      entries: {
        [`${PROJECT}:${A}`]: [
          { lens: "want", topic_id: "t1", name: "Refund status" },
        ],
      },
    });
    render(drawer({ navigationContext: LIST }));
    expect(screen.getByTestId("reading-held")).toBeInTheDocument();
    // Asked for beside the words, not after them.
    await waitFor(() => expect(readings(server)).toHaveLength(1));
    expect(await claim()).toBeVisible();
    await letGo();
    await showsTurns([1, 2, 3]);
    // It still opens at its beginning.
    expect(document.querySelectorAll(".reply.open")).toHaveLength(3);
  });

  it("says the outcome in the same words wherever it was opened", async () => {
    serveRead(
      { [A]: rows(3, 2) },
      { [A]: read(A, 3, 2, { outcome: "partial" }) },
    );
    const labels = { partial: "Partly" };
    render(drawer({ topic: TOPIC, awaitsReading: true, labels }));
    expect(await claim()).toBeVisible();
    expect(document.querySelector(".claimed")).toHaveTextContent(
      /Partly resolved/,
    );
  });

  it("only tints a turn in sight, until somebody goes to it", async () => {
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue({
      top: 0,
      bottom: 100,
      left: 0,
      right: 100,
      width: 100,
      height: 100,
    });
    serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    render(drawer());
    await showsTurns([1, 2, 3]);
    expect(await claim()).toBeVisible();
    await waitFor(() =>
      expect(document.querySelector("#turn-2")).toHaveClass("soft"),
    );
    expect(here(2)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Broke in turn 2" }));
    expect(document.querySelector("#turn-2")).not.toHaveClass("soft");
    expect(here(2)).toHaveTextContent("Broke here");
  });

  it("looks through what the tools gave back in the turn that broke, and in no other", async () => {
    const server = serveRead(
      { [A]: rows(3, 2, { tool_count: 1 }) },
      { [A]: read(A, 3, 2) },
      { details: { [TRACE(2)]: { trace: {}, observation_spans: [] } } },
    );
    render(drawer());
    expect(await claim()).toBeVisible();
    const details = () =>
      server.asked.filter(({ path }) => path.startsWith("/tracer/trace/"));
    await waitFor(() => expect(details()).toHaveLength(1));
    expect(details()[0].path).toContain(TRACE(2));
  });

  it("hides the reading while one answers labels, and says so", async () => {
    app.canEdit = true;
    serveRead(
      { [A]: rows(3, 2) },
      { [A]: read(A, 3, 2) },
      { labels: [label(1, "Resolved", "thumbs_up_down")] },
    );
    render(drawer());
    expect(await claim()).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Annotate" }));
    const form = await screen.findByTestId("session-annotate-form");
    expect(form).toHaveTextContent(
      "The AI's reading is hidden while you answer.",
    );
    expect(here(2)).toBeNull();
    expect(document.querySelector(".claimed")).toBeNull();
    fireEvent.click(within(form).getByRole("button", { name: "Show" }));
    expect(
      within(form).getByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
    await waitFor(() => expect(here(2)).toHaveTextContent("Broke here"));
  });

  it("moves no label when the reading comes after the form", async () => {
    app.canEdit = true;
    useScreenChoices.setState({ annotating: true });
    const server = serveRead(
      { [A]: rows(3, 2) },
      { [A]: read(A, 3, 2) },
      { labels: [label(1, "Resolved", "thumbs_up_down")] },
    );
    let letGo;
    server.gate = new Promise((resolve) => {
      letGo = resolve;
    });
    render(drawer({ navigationContext: LIST }));
    const form = await screen.findByTestId("session-annotate-form");
    await act(async () => letGo());
    const line = await within(form).findByText(/reading is hidden/);
    const fields = form.querySelector(".fields");
    expect(
      fields.compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("A session opened from its topic", () => {
  const fromTopic = (id, n, at) => ({
    topic: TOPIC,
    known: known(id, n, at),
    awaitsReading: true,
  });

  it("says from the first paint what its row knows, and opens where it broke", async () => {
    const server = serveRead({ [A]: rows(6, 5) }, { [A]: read(A, 6, 5) });
    const letGo = server.hold(page(0));
    render(drawer(fromTopic(A, 6, 5)));
    expect(await claim()).toBeVisible();
    expect(screen.getByTestId("session-facts")).toHaveTextContent(/user-42/);
    // The reading is asked for beside the words.
    await waitFor(() => expect(readings(server)).toHaveLength(1));
    await letGo();
    await waitFor(() => expect(here(5)).toHaveTextContent("Broke here"));
    expect(document.querySelector("#turn-5")).toHaveClass("at");
    expect(document.querySelector("#turn-5 .reply")).toHaveClass("open");
    expect(document.querySelectorAll(".reply.open")).toHaveLength(1);
    // Nobody has seen the words without it.
    expect(document.querySelector(".turn.soft")).toBeNull();
  });

  it("reads the page it broke on when that is not the first", async () => {
    const server = serveRead({ [A]: rows(35, 28) }, { [A]: read(A, 35, 28) });
    render(drawer(fromTopic(A, 35, 28)));
    await waitFor(() => expect(here(28)).toHaveTextContent("Broke here"));
    expect(document.querySelector("#turn-28")).toHaveClass("at");
    // The one between stays where it is.
    expect(server.words()).toEqual(["page 0 of 0", "page 2 of 0"]);
  });

  it("leaves the turn to the server while only some turns are here", async () => {
    // The agent said the quoted words in a turn of the first page as well.
    const twice = rows(35, 28);
    twice[3] = { ...twice[3], output: BROKEN };
    const server = serveRead({ [A]: twice }, { [A]: read(A, 35, 28) });
    let letGo;
    server.gate = new Promise((resolve) => {
      letGo = resolve;
    });
    render(drawer(fromTopic(A, 35, 28)));
    await waitFor(() => expect(server.words()).toEqual(["page 0 of 0"]));
    await soon();
    expect(here(4)).toBeNull();
    await act(async () => letGo());
    await waitFor(() => expect(here(28)).toHaveTextContent("Broke here"));
    expect(document.querySelector("#turn-28")).toHaveClass("at");
    expect(here(4)).toBeNull();
  });

  it("does not wait for a reading that does not come", async () => {
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    let letGo;
    server.gate = new Promise((resolve) => {
      letGo = resolve;
    });
    // A link into the topic: its row is not known.
    render(drawer({ topic: TOPIC, awaitsReading: true }));
    await showsTurns([1, 2, 3]);
    expect(document.querySelectorAll(".reply.open")).toHaveLength(3);
    await act(async () => letGo());
    expect(await claim()).toBeVisible();
    // It stays where it opened.
    expect(document.querySelectorAll(".reply.open")).toHaveLength(3);
  });

  it("keeps what was read of a session whose text is gone", async () => {
    serveRead({ [B]: rows(2, 1) }, { [A]: read(A, 3, 2) });
    render(drawer(fromTopic(A, 3, 2)));
    expect(await claim()).toBeVisible();
    expect(
      await screen.findByText(
        "The words of this session are no longer stored.",
      ),
    ).toBeVisible();
    expect(screen.queryByTestId("session-missing")).toBeNull();
  });
});

describe("The AI's reading, switched off", () => {
  const more = () =>
    fireEvent.click(screen.getByRole("button", { name: "More" }));

  it("is not asked for and not shown in Observe, until it is switched on", async () => {
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    const view = render(drawer());
    expect(await claim()).toBeVisible();
    more();
    const item = await screen.findByRole("menuitemcheckbox", {
      name: "AI reading",
    });
    expect(item).toHaveAttribute("aria-checked", "true");
    fireEvent.click(item);
    await waitFor(() =>
      expect(document.querySelector(".claimed, .here")).toBeNull(),
    );
    view.unmount();

    // The next time as well: not even a place is held.
    server.asked.length = 0;
    render(drawer({ rowData: { session_id: A }, awaitsReading: true }));
    await showsTurns([1, 2, 3]);
    await soon(120);
    expect(readings(server)).toEqual([]);
    expect(screen.queryByTestId("reading-held")).toBeNull();
    more();
    fireEvent.click(
      await screen.findByRole("menuitemcheckbox", { name: "AI reading" }),
    );
    expect(await claim()).toBeVisible();
  });

  it("is not spoken of in a project without Topics", async () => {
    gate.answer = SHUT;
    useScreenChoices.setState({ reading: false });
    const server = serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    render(drawer());
    await showsTurns([1, 2, 3]);
    await soon(120);
    more();
    await screen.findByRole("menuitem", { name: "Copy session ID" });
    expect(screen.queryByText("AI reading")).toBeNull();
    expect(readings(server)).toEqual([]);
  });

  it("is there all the same for a session opened from its topic", async () => {
    useScreenChoices.setState({ reading: false });
    serveRead({ [A]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    render(drawer({ topic: TOPIC, known: known(A, 3, 2) }));
    expect(await claim()).toBeVisible();
    more();
    await screen.findByRole("menuitem", { name: "Copy session ID" });
    expect(screen.queryByText("AI reading")).toBeNull();
  });
});

describe("The list a conversation was opened from", () => {
  const ids = [A, B];
  // What the topic page's own list does with what the screen gives it.
  function List({ onPick, onShow, onClose, register }) {
    const at = useRef(0);
    const line = useRef(null);
    useEffect(() => {
      register((way) => {
        at.current += way;
        onShow(ids[at.current]);
      });
      line.current.focus();
      return () => register(null);
      // Once, as it opens.
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);
    return (
      <div className="list" role="group" aria-label="The list">
        <button type="button" ref={line} onClick={() => onPick(B)}>
          The other one
        </button>
        <button type="button" onClick={() => onClose({ back: true })}>
          Close the list
        </button>
      </div>
    );
  }
  function Page({ onSeen = () => {}, ...props }) {
    const [id, setId] = useState(A);
    const index = ids.indexOf(id);
    return drawer({
      rowData: { session_id: id },
      topic: TOPIC,
      known: known(id, 3, 2),
      awaitsReading: true,
      onSeen,
      walk: {
        index,
        total: 2,
        which: "unresolved",
        prevId: ids[index - 1] ?? null,
        nextId: ids[index + 1] ?? null,
        List,
        onOpen: setId,
      },
      ...props,
    });
  }
  const box = () => screen.getByTestId("session-screen");
  const serveBoth = () =>
    serveRead(
      { [A]: rows(3, 2), [B]: rows(3, 2) },
      { [A]: read(A, 3, 2), [B]: read(B, 3, 2) },
    );
  const place = () =>
    screen.findByRole("button", { name: /^Session 1 of 2 unresolved/ });

  it("opens from its place, and Escape goes back to where one was", async () => {
    serveBoth();
    const onSeen = vi.fn();
    render(<Page onSeen={onSeen} />);
    await waitFor(() => expect(onSeen).toHaveBeenCalledWith(A), {
      timeout: 4000,
    });
    fireEvent.click(await place());
    const line = screen.getByRole("button", { name: "The other one" });
    expect(line).toHaveFocus();
    // J moves in the list: the words follow and the focus stays.
    fireEvent.keyDown(line, { key: "j" });
    await showsSession(B);
    await waitFor(() => expect(here(2)).toHaveTextContent("Broke here"));
    expect(line).toHaveFocus();
    await soon(1200);
    // Run past is not opened.
    expect(onSeen).not.toHaveBeenCalledWith(B);
    fireEvent.keyDown(line, { key: "Escape" });
    await showsSession(A);
    expect(screen.queryByRole("group", { name: "The list" })).toBeNull();
    expect(await place()).toHaveFocus();
  });

  it("closes with the one that is picked, whose words take the focus", async () => {
    serveBoth();
    render(<Page />);
    fireEvent.click(await place());
    fireEvent.click(screen.getByRole("button", { name: "The other one" }));
    await showsSession(B);
    expect(screen.queryByRole("group", { name: "The list" })).toBeNull();
    await waitFor(() => expect(box().querySelector(".talk")).toHaveFocus());
  });

  it("is walked from the reading without leaving it", async () => {
    serveBoth();
    render(<Page />);
    const right = () => screen.findByRole("button", { name: "Right" });
    (await right()).focus();
    fireEvent.keyDown(await right(), { key: "j" });
    await showsSession(B);
    await waitFor(async () => expect(await right()).toHaveFocus());
  });

  // Of a list that knows nothing of readings.
  const plain = { topic: null, known: null, awaitsReading: false };

  it("is walked from the reading also where the next one's comes later", async () => {
    const server = serveBoth();
    let letGo;
    server.later[B] = new Promise((resolve) => {
      letGo = resolve;
    });
    render(<Page {...plain} />);
    const right = () => screen.findByRole("button", { name: "Right" });
    (await right()).focus();
    fireEvent.keyDown(await right(), { key: "j" });
    expect(box()).toHaveFocus();
    await showsSession(B);
    await act(async () => letGo());
    await waitFor(async () => expect(await right()).toHaveFocus());
    expect(box()).toHaveAttribute("data-session-id", B);
  });

  it("has the next one's reading from its first paint", async () => {
    const server = serveBoth();
    render(<Page {...plain} />);
    expect(await claim()).toBeVisible();
    await waitFor(() =>
      expect(readings(server).map(({ params }) => params.unit_id)).toEqual([
        A,
        B,
      ]),
    );
    await soon();
    fireEvent.keyDown(box(), { key: "j" });
    expect(box()).toHaveAttribute("data-session-id", B);
    expect(
      screen.getByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
    await soon();
    expect(readings(server)).toHaveLength(2);
  });

  it("reads the evals of one that is gone to only once it has settled", async () => {
    const passed = {
      id: "e1",
      eval_name: "Tone",
      result: "Passed",
      score: null,
      status: "completed",
      detail: { output_bool: 1 },
      created_at: "2026-12-01T10:00:00Z",
    };
    const server = serveRead(
      { [A]: rows(3, 2), [B]: rows(3, 2) },
      { [A]: read(A, 3, 2), [B]: read(B, 3, 2) },
      { evals: [passed] },
    );
    const pass = holdMoments(400);
    render(<Page {...plain} />);
    expect(await claim()).toBeVisible();
    // Of the one that was opened at once.
    await waitFor(() => expect(server.evalsAsked()).toBe(1));
    fireEvent.keyDown(box(), { key: "j" });
    await showsSession(B);
    expect(await claim()).toBeVisible();
    await soon();
    expect(server.evalsAsked()).toBe(1);
    await pass();
    await waitFor(() => expect(server.evalsAsked()).toBe(2));
  });

  it("gives the focus to the words of a next one that was not read", async () => {
    serveRead({ [A]: rows(3, 2), [B]: rows(3, 2) }, { [A]: read(A, 3, 2) });
    render(<Page {...plain} />);
    const right = await screen.findByRole("button", { name: "Right" });
    right.focus();
    fireEvent.keyDown(right, { key: "j" });
    await showsSession(B);
    await waitFor(() => expect(box().querySelector(".talk")).toHaveFocus());
    expect(screen.queryByRole("button", { name: "Right" })).toBeNull();
  });
});
