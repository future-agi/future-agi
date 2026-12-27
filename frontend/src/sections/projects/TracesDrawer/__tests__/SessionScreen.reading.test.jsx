import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  label,
  LIST,
  page,
  PROJECT,
  resetApp,
  serve,
  SESSION,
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
      : { output: `Reply ${k + 1}. ${"It says a good deal more. ".repeat(20)}` },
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
/** The server of the fixture, which also knows what was read. */
const serveRead = (sessions, readings, more = {}) => {
  const server = serve({ sessions, ...more });
  const others = axios.defaults.adapter;
  axios.defaults.adapter = async (config) => {
    const path = String(config.url).split("?")[0];
    if (!isReading({ path })) return others(config);
    server.asked.push({ method: config.method, path, params: config.params });
    await server.gate;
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
  gate.answer = OPEN;
  window.innerWidth = 1440;
  useScreenChoices.setState({ width: null, figure: null, annotating: false });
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
