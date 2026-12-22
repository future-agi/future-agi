import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ query: null }));

vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: () => state.query,
}));
// The trace reads keep the real endpoint paths (apiPath); only the request
// itself is answered here.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { ...actual.default, get: vi.fn() } };
});

import axios, { endpoints } from "src/utils/axios";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords } from "../whyApi";
import WhyPage from "../WhyPage";
import { explanation } from "./whyFixtures";
import {
  AFTER_TRACE,
  BEFORE_TRACE,
  LONG_PATH,
  PATH,
  STAGE_EXAMPLE_PAIR,
  STAGE_FLIPS,
  behaviour,
} from "./whyBehaviourFixtures";

// What the behaviour section adds on top of its rows, path and pair: each
// step's median time and the marked last step in the path, the example's
// Transcript | Trace switch, and "See all N" into Ask.

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

const withResult = (result) => loaded(explanation({ result }));

// The matched pairs the behaviour stage saved, with the summary's other
// parts as in the fixture.
const withPairs = (summary = {}) =>
  withResult({
    behaviour: behaviour({
      summary: {
        flips: STAGE_FLIPS,
        example_pair: STAGE_EXAMPLE_PAIR,
        ...summary,
      },
    }),
  });

function TracePage() {
  const { observeId, traceId } = useParams();
  return <div data-testid="trace-page">{`${observeId} ${traceId}`}</div>;
}

// Stands in for Observe Ask tab, keeping the link it was opened with.
function AskPage() {
  const { observeId } = useParams();
  const location = useLocation();
  return (
    <div
      data-testid="ask-page"
      data-project={observeId}
      data-search={location.search}
    />
  );
}

const renderPage = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[URL]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<WhyPage />}
            />
            <Route
              path="/dashboard/insights/:observeId/ask"
              element={<AskPage />}
            />
            <Route
              path="/dashboard/observe/:observeId/trace/:traceId"
              element={<TracePage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

const pathList = (side) =>
  screen.getByRole("list", { name: `${side}, most common path` });
const chipOf = (item) => item.querySelector(".MuiChip-root");

// Two runs' span trees as the trace detail read returns them.
const span = (id, name, kind, ms, more = {}) => ({
  id,
  name,
  observation_type: kind,
  latency_ms: ms,
  status: "OK",
  ...more,
});
const node = (observed, children = []) => ({
  observation_span: observed,
  children,
});
// Before: the run checks the order, refunds, sets a reminder and replies.
const BEFORE_DETAIL = {
  observation_spans: [
    node(span("r1", "agent.run", "agent", 4100), [
      node(span("s1", "support-main", "llm", 1300, { model: "gpt-5" })),
      node(span("s2", "order.lookup", "tool", 420)),
      node(span("s3", "refund.create", "tool", 1200)),
      node(span("s4", "reminder.create", "tool", 310)),
      node(span("s5", "reply", "llm", 1900, { model: "gpt-5" })),
    ]),
  ],
};
// After: another model plans, no reminder is set and the reply errors.
const AFTER_DETAIL = {
  observation_spans: [
    node(span("q1", "agent.run", "agent", 2900), [
      node(span("t1", "support-main", "llm", 1250, { model: "gpt-5-mini" })),
      node(span("t2", "order.lookup", "tool", 410)),
      node(span("t3", "refund.create", "tool", 1200)),
      node(
        span("t5", "reply", "llm", 1300, { model: "gpt-5", status: "ERROR" }),
      ),
    ]),
  ],
};

const answer = (details) => (url) => {
  const found = Object.entries(details).find(
    ([trace]) => url === endpoints.project.getTrace(trace),
  );
  return found
    ? Promise.resolve({ data: { result: found[1] } })
    : Promise.reject(new Error("Not found"));
};

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  axios.get.mockReset();
  axios.get.mockImplementation(
    answer({ [BEFORE_TRACE]: BEFORE_DETAIL, [AFTER_TRACE]: AFTER_DETAIL }),
  );
  state.query = withResult({ behaviour: behaviour() });
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
  globalThis.sessionStorage?.clear();
});

describe("The path's times and marked last step", () => {
  const timed = (steps, times) =>
    steps.map((step, index) => ({ ...step, ms: times[index] }));
  const TIMED_PATH = {
    a: { ...PATH.a, steps: timed(PATH.a.steps, [420, 1200, 310, 1900]) },
    b: { ...PATH.b, steps: timed(PATH.b.steps, [410, 1200, null, 1300]) },
  };
  const LAST_STEP = "reply, last step of runs with the change";

  it("draws the last step of the runs with the change in the failure colour, and only it", () => {
    state.query = withResult({
      behaviour: behaviour({
        summary: { path: TIMED_PATH, flips: STAGE_FLIPS },
      }),
    });
    renderPage();
    // The rows, the path and the flip bar pass the word cap, so the path
    // starts folded behind its button.
    fireEvent.click(screen.getByRole("button", { name: "Top path" }));
    const failing = within(pathList("Prompt v2.4")).getByRole("listitem", {
      name: LAST_STEP,
    });
    expect(failing).toHaveAttribute("data-failing", "true");
    expect(chipOf(failing)).toHaveClass("MuiChip-colorError");
    const marked = screen
      .getAllByRole("listitem")
      .filter((item) => item.dataset.failing === "true");
    expect(marked).toHaveLength(1);
    expect(marked[0]).toBe(failing);
    const other = within(pathList("Other versions")).getByRole("listitem", {
      name: "reply",
    });
    expect(chipOf(other)).not.toHaveClass("MuiChip-colorError");
  });

  it("shows each step's median time in its tooltip, which the keyboard reaches", async () => {
    state.query = withResult({
      behaviour: behaviour({ summary: { path: TIMED_PATH } }),
    });
    renderPage();
    const lookup = within(pathList("Other versions")).getByRole("listitem", {
      name: "order.lookup",
    });
    expect(chipOf(lookup)).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(chipOf(lookup));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "order.lookup · median 420 ms",
    );
  });

  it("names the marked last step and its time in its tooltip", async () => {
    state.query = withResult({
      behaviour: behaviour({
        summary: { path: TIMED_PATH, flips: STAGE_FLIPS },
      }),
    });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Top path" }));
    const failing = within(pathList("Prompt v2.4")).getByRole("listitem", {
      name: LAST_STEP,
    });
    fireEvent.mouseOver(chipOf(failing));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "reply · median 1.3 s · last step of runs with the change",
    );
  });

  it("gives a saved path with no times no extra tab stops", () => {
    renderPage();
    const lookup = within(pathList("Other versions")).getByRole("listitem", {
      name: "order.lookup",
    });
    expect(chipOf(lookup)).not.toHaveAttribute("tabindex");
  });

  it.each([
    [
      "the metric has no better side",
      {
        request: {
          metric: { type: "system_metric", id: "span_count" },
          label: "Spans",
          window: {},
        },
      },
      {},
    ],
    ["the path was cut", {}, { summary: { path: LONG_PATH } }],
    ["a new eval scored the same runs", {}, { family: "measurement" }],
    [
      "no matched pair went worse",
      {},
      { summary: { flips: { ...STAGE_FLIPS, worse: 0 } } },
    ],
    ["no matched pairs were saved", {}, { summary: { flips: null } }],
  ])("colours no step when %s", (_l, rest, { summary, family }) => {
    // Every case but the last two has pairs that went worse.
    state.query = loaded(
      explanation({
        ...rest,
        result: {
          behaviour: behaviour({
            summary: { flips: STAGE_FLIPS, ...summary },
          }),
          ...(family && { family }),
        },
      }),
    );
    renderPage();
    const fold = screen.queryByRole("button", { name: "Top path" });
    if (fold) fireEvent.click(fold);
    expect(screen.getByTestId("why-path-diff")).toBeInTheDocument();
    const marked = screen
      .getAllByRole("listitem")
      .filter((item) => item.dataset.failing === "true");
    expect(marked).toHaveLength(0);
  });
});

describe("The example's trace view", () => {
  const pairOf = () => screen.getByTestId("why-example-pair");
  const spanRows = (column) =>
    within(within(column).getByRole("list")).getAllByRole("listitem");
  const rowIn = (item) => item.querySelector('[data-testid="why-trace-row"]');

  it("starts on the transcript and reads no trace until Trace is picked", () => {
    state.query = withPairs();
    renderPage();
    const transcript = within(pairOf()).getByRole("button", {
      name: "Transcript",
    });
    expect(transcript).toHaveAttribute("aria-pressed", "true");
    expect(
      within(pairOf()).getByText("Sorry, I can't change bookings."),
    ).toBeInTheDocument();
    const traceReads = axios.get.mock.calls.filter(([url]) =>
      [BEFORE_TRACE, AFTER_TRACE].some(
        (trace) => url === endpoints.project.getTrace(trace),
      ),
    );
    expect(traceReads).toHaveLength(0);
  });

  it("switches to both runs' span trees, lined up step by step", async () => {
    state.query = withPairs();
    renderPage();
    fireEvent.click(within(pairOf()).getByRole("button", { name: "Trace" }));
    const traces = await screen.findByTestId("why-pair-traces");
    // Each run is read by its trace id, pinned to the explanation's project.
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.project.getTrace(BEFORE_TRACE),
      { params: { project_id: "p1" } },
    );
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.project.getTrace(AFTER_TRACE),
      { params: { project_id: "p1" } },
    );
    const before = within(traces).getByTestId("why-trace-before");
    const after = within(traces).getByTestId("why-trace-after");
    expect(spanRows(before)).toHaveLength(5);
    expect(spanRows(after)).toHaveLength(5);
    // The reminder only the before run set is a ghost on the after side, on
    // the same row.
    expect(spanRows(before)[3]).toHaveTextContent("reminder.create");
    const ghost = rowIn(spanRows(after)[3]);
    expect(ghost).toHaveAttribute("data-ghost", "true");
    expect(ghost).toHaveTextContent("reminder.create");
    expect(ghost).toHaveTextContent("not called");
    // The model that changed shows inline, on the after side only.
    expect(within(after).getByTestId("why-trace-diff")).toHaveTextContent(
      "model gpt-5 → gpt-5-mini",
    );
    expect(within(before).queryByTestId("why-trace-diff")).toBeNull();
    // The two spans alike on both sides fold into one row.
    expect(spanRows(before)[2]).toHaveTextContent("2 spans same");
    expect(spanRows(after)[2]).toHaveTextContent("2 spans same");
    // The errored reply is marked.
    expect(rowIn(spanRows(after)[4])).toHaveAttribute("data-error", "true");
    expect(rowIn(spanRows(before)[4])).toHaveAttribute("data-error", "false");
  });

  it("names each run and says a span its session ran elsewhere", async () => {
    const { before, after } = STAGE_EXAMPLE_PAIR;
    state.query = withPairs({
      example_pair: {
        before,
        // The after session set the reminder in another exchange.
        after: { ...after, tools: ["reminder.create", "slot_available"] },
      },
    });
    renderPage();
    fireEvent.click(within(pairOf()).getByRole("button", { name: "Trace" }));
    const traces = await screen.findByTestId("why-pair-traces");
    // Each column names its run as the transcript card does.
    const label = (which) =>
      within(within(traces).getByTestId(which)).getByTestId("why-trace-label");
    expect(label("why-trace-after")).toHaveTextContent(after.label);
    expect(label("why-trace-before")).toHaveTextContent(before.label);
    const column = within(traces).getByTestId("why-trace-after");
    const ghost = rowIn(spanRows(column)[3]);
    expect(ghost).toHaveAttribute("data-ghost", "true");
    expect(ghost).toHaveAttribute("data-elsewhere", "true");
    expect(ghost).toHaveTextContent("reminder.create");
    expect(ghost).toHaveTextContent("in another exchange");
    expect(ghost).not.toHaveTextContent("not called");
  });

  it("draws both columns' bars on one time scale", async () => {
    state.query = withPairs();
    renderPage();
    fireEvent.click(within(pairOf()).getByRole("button", { name: "Trace" }));
    const traces = await screen.findByTestId("why-pair-traces");
    const bar = (which) =>
      within(spanRows(within(traces).getByTestId(which))[4]).getByTestId(
        "why-trace-bar",
      );
    // The before run's reply is the longest span under a root; the after
    // run's shorter reply draws shorter on the same scale.
    expect(bar("why-trace-before")).toHaveStyle({ width: "100%" });
    expect(bar("why-trace-after")).not.toHaveStyle({ width: "100%" });
  });

  it("opens each run in Tracing", async () => {
    state.query = withPairs();
    renderPage();
    fireEvent.click(within(pairOf()).getByRole("button", { name: "Trace" }));
    const traces = await screen.findByTestId("why-pair-traces");
    expect(
      within(traces).getByRole("link", {
        name: "Open the before trace in Tracing",
      }),
    ).toHaveAttribute("href", `/dashboard/observe/p1/trace/${BEFORE_TRACE}`);
    const open = within(traces).getByRole("link", {
      name: "Open the after trace in Tracing",
    });
    expect(open).toHaveTextContent(/^Open trace$/);
    fireEvent.click(open);
    expect(screen.getByTestId("trace-page")).toHaveTextContent(
      `p1 ${AFTER_TRACE}`,
    );
  });

  it("goes back to the transcript", async () => {
    state.query = withPairs();
    renderPage();
    fireEvent.click(within(pairOf()).getByRole("button", { name: "Trace" }));
    await screen.findByTestId("why-pair-traces");
    fireEvent.click(
      within(pairOf()).getByRole("button", { name: "Transcript" }),
    );
    expect(screen.queryByTestId("why-pair-traces")).toBeNull();
    expect(
      within(pairOf()).getByText("Yes, it is moved to Friday."),
    ).toBeInTheDocument();
  });

  it("offers a retry when a trace cannot be read", async () => {
    axios.get.mockImplementation(() => Promise.reject(new Error("Gone")));
    state.query = withPairs();
    renderPage();
    fireEvent.click(within(pairOf()).getByRole("button", { name: "Trace" }));
    expect(
      await screen.findByText("Could not load the traces"),
    ).toBeInTheDocument();
    const calls = axios.get.mock.calls.length;
    axios.get.mockImplementation(
      answer({ [BEFORE_TRACE]: BEFORE_DETAIL, [AFTER_TRACE]: AFTER_DETAIL }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByTestId("why-pair-traces")).toBeInTheDocument();
    expect(axios.get.mock.calls.length).toBeGreaterThan(calls);
  });

  it("has no Trace switch for a pair saved without trace ids", () => {
    const { before, after } = STAGE_EXAMPLE_PAIR;
    state.query = withPairs({
      example_pair: {
        before: { ...before, trace_id: "" },
        after: { ...after, trace_id: "" },
      },
    });
    renderPage();
    expect(
      within(pairOf()).queryByRole("button", { name: "Trace" }),
    ).toBeNull();
  });
});

describe("See all", () => {
  it("opens Observe Ask with every trace after the change and the failing question", () => {
    state.query = withPairs();
    renderPage();
    const seeAll = screen.getByTestId("why-example-see-all");
    // N is the matched pairs that went worse.
    expect(seeAll).toHaveTextContent(/^See all 31$/);
    fireEvent.click(seeAll);
    const ask = screen.getByTestId("ask-page");
    expect(ask).toHaveAttribute("data-project", "p1");
    const params = new URLSearchParams(ask.dataset.search);
    expect(params.get("new")).toBe("1");
    expect(params.get("unit")).toBe("traces");
    expect(readHandoff(params.get("seed"))).toEqual({
      unit: "traces",
      filters: [],
      dateOption: "Custom",
      window: ["2026-11-24T22:00:00.000Z", "2026-12-02T00:00:00.000Z"],
      label: "Whole project · Nov 24 – Dec 1",
      source: "Change explanation",
      windows: {
        before: ["2026-11-18T00:00:00.000Z", "2026-11-24T22:00:00.000Z"],
        after: ["2026-11-24T22:00:00.000Z", "2026-12-02T00:00:00.000Z"],
      },
      split: {
        lane: "prompt",
        value: "3f1c9a52-0000-4000-8000-000000000024",
        label: "Prompt v2.4",
      },
      problem: "Yes",
      // The run leads back to this explanation.
      back: {
        label: "Back to the explanation",
        href: expect.any(String),
        from: "From the explanation",
      },
      questions: [
        {
          question: "Did this trace fail Task completion?",
          answerType: "yes_no",
        },
      ],
    });
  });

  it.each([
    ["no pair went worse", { flips: { ...STAGE_FLIPS, worse: 0 } }],
    ["no counts were saved", { flips: null }],
  ])("is not offered when %s", (_l, summary) => {
    state.query = withPairs(summary);
    renderPage();
    expect(screen.getByTestId("why-example-pair")).toBeInTheDocument();
    expect(screen.queryByTestId("why-example-see-all")).toBeNull();
  });

  it("keeps the example's title row to a few words", () => {
    state.query = withPairs();
    renderPage();
    const heading = within(screen.getByTestId("why-example-pair")).getByRole(
      "heading",
      { level: 4, name: "One example" },
    );
    // "One example", "Transcript", "Trace" and "See all 31".
    expect(wordsIn(heading.parentElement)).toBeLessThanOrEqual(8);
  });
});
