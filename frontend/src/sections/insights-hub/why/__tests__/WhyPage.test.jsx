import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  query: null,
  apex: [],
  fetches: 0,
  deployment: { isCloud: false },
  // A flag answer to use instead of the real one, e.g. still pending.
  flag: null,
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    state.apex.push(props);
    return <div data-testid="apex" />;
  },
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => state.deployment,
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: vi.fn(async () => true),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../whyExplainerFlag", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useWhyExplainerFlag: () => state.flag ?? actual.useWhyExplainerFlag(),
  };
});
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: (id, { enabled }) => {
    if (enabled) state.fetches += 1;
    return state.query;
  },
}));

import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords } from "../whyApi";
import WhyPage from "../WhyPage";
import {
  ALL_STATES_SOURCES,
  PROMPT_EVENT,
  explanation,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

const failed = (statusCode, data = undefined) => ({
  data,
  error: { statusCode },
  isError: true,
  isPending: false,
  refetch: vi.fn(),
});

const pageTree = (url = URL) => (
  <ThemeProvider theme={theme}>
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route
          path="/dashboard/insights/:observeId/reports/why/:explanationId"
          element={<WhyPage />}
        />
        <Route path="/404" element={<div>not found page</div>} />
      </Routes>
    </MemoryRouter>
  </ThemeProvider>
);
const renderPage = (url = URL) => render(pageTree(url));

// Words in an element as the budget counts them, text node by text node, so
// words in sibling elements are not run together.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

const strip = () => screen.getByRole("list", { name: "Sources checked" });
const chipOf = (lane) =>
  within(strip())
    .getAllByRole("button")
    .find((chip) => chip.getAttribute("data-lane") === lane);
const chipOrder = () =>
  within(strip())
    .getAllByRole("button")
    .map((chip) => chip.getAttribute("data-lane"));
const groups = () =>
  [...strip().children].filter((child) => child.hasAttribute("data-state"));
const groupOrder = () =>
  groups().map((group) => group.getAttribute("data-state"));

// The headline's ⓘ, opened from its button.
async function howWeKnow() {
  fireEvent.mouseOver(screen.getByRole("button", { name: "How we know" }));
  return screen.findByRole("tooltip");
}

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  state.query = loaded(explanation());
  state.apex = [];
  state.fetches = 0;
  state.deployment = { isCloud: false };
  state.flag = null;
  vi.mocked(trackEvent).mockClear();
  vi.mocked(copyToClipboard).mockClear().mockResolvedValue(true);
  vi.mocked(enqueueSnackbar).mockClear();
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("The Checked strip", () => {
  it("shows eight chips with the states from the snapshot", () => {
    renderPage();
    const chips = within(strip()).getAllByRole("button");
    expect(chips).toHaveLength(8);
    expect(
      Object.fromEntries(
        chips.map((chip) => [
          chip.getAttribute("data-lane"),
          chip.getAttribute("data-state"),
        ]),
      ),
    ).toEqual({
      prompt: "cause",
      model: "not_it",
      agent: "not_connected",
      tool: "not_connected",
      kb: "not_connected",
      gateway: "not_connected",
      eval: "not_connected",
      traffic: "not_connected",
    });
  });

  it("shows a lane with no data source as Connect, never as no change", () => {
    renderPage();
    const group = strip().querySelector('[data-state="not_connected"]');
    expect(within(group).getByText("Connect")).toBeInTheDocument();
    expect(within(group).getAllByRole("button")).toHaveLength(6);
    expect(
      screen.getByRole("button", {
        name: "KB (Knowledge base), Not connected",
      }),
    ).toBeInTheDocument();
    expect(strip().querySelector('[data-state="no_change"]')).toBeNull();
    // Each not-connected chip carries its own mark.
    expect(
      within(chipOf("gateway")).getByTestId("why-unconnected-mark"),
    ).toBeInTheDocument();
  });

  it("does not put the link colour on Connect, which is not a control", () => {
    renderPage();
    const group = strip().querySelector('[data-state="not_connected"]');
    const word = within(group).getByText("Connect");
    expect(word).toHaveStyle({ color: theme.palette.text.tertiary });
    expect(word).not.toHaveStyle({ color: theme.palette.text.link });
  });

  it("names each chip starting with the word it shows", () => {
    renderPage();
    expect(chipOf("kb")).toHaveTextContent("KB");
    expect(chipOf("kb")).toHaveAccessibleName(
      "KB (Knowledge base), Not connected",
    );
    expect(chipOf("traffic")).toHaveAccessibleName(
      "Traffic (Kinds of requests), Not connected",
    );
    expect(chipOf("prompt")).toHaveAccessibleName("Prompts, Cause");
  });

  it("keeps no-change chips at full opacity, so their text stays readable", () => {
    state.query = loaded(
      explanation({ result: { sources: ALL_STATES_SOURCES, lanes: [] } }),
    );
    renderPage();
    expect(chipOf("gateway").getAttribute("data-state")).toBe("no_change");
    expect(chipOf("gateway")).not.toHaveStyle({ opacity: "0.6" });
  });

  it("colours the cause mark only when the metric has a worse side", () => {
    const { unmount } = renderPage();
    expect(
      within(chipOf("prompt")).getByTestId("why-cause-mark"),
    ).toHaveStyle({ backgroundColor: theme.palette.status.danger.solid });
    unmount();

    state.query = loaded(
      explanation({
        request: {
          metric: { type: "system_metric", id: "span_count" },
          label: "Spans",
          window: {},
        },
      }),
    );
    renderPage();
    expect(
      within(chipOf("prompt")).getByTestId("why-cause-mark"),
    ).toHaveStyle({ backgroundColor: theme.palette.text.primary });
  });

  it("shows a lane the snapshot leaves out, or reports unread, as Connect", () => {
    state.query = loaded(
      explanation({
        result: {
          // Model is missing, and KB says "no change" although the run
          // found no data source for it.
          sources: [
            { source: "prompt", state: "cause", word: "Prompt v2.4" },
            { source: "kb", state: "no_change", word: "No change" },
            { source: "tool", state: "something_new", word: "?" },
          ],
        },
      }),
    );
    renderPage();
    const group = strip().querySelector('[data-state="not_connected"]');
    expect(within(group).getAllByRole("button")).toHaveLength(7);
    expect(strip().querySelector('[data-state="no_change"]')).toBeNull();
  });

  it("orders the groups cause, part cause, not it, came after, not checked, no change, connect", () => {
    state.query = loaded(
      explanation({
        result: {
          sources: ALL_STATES_SOURCES,
          confidence: "likely",
          lanes: [],
        },
      }),
    );
    renderPage();
    expect(groupOrder()).toEqual([
      "cause",
      "partly",
      "not_it",
      "after",
      "not_tested",
      "no_change",
      "not_connected",
    ]);
    // Inside a group, lanes keep their order (gateway before traffic).
    expect(chipOrder()).toEqual([
      "model",
      "prompt",
      "tool",
      "eval",
      "kb",
      "gateway",
      "traffic",
      "agent",
    ]);
    const labels = groups().map((group) =>
      group.firstElementChild.getAttribute("role") === "listitem"
        ? null
        : group.firstElementChild.textContent,
    );
    expect(labels).toEqual([
      "Cause",
      "Part cause",
      "Not it",
      "Came after",
      "Not checked",
      null,
      "Connect",
    ]);
  });

  it.each([
    ["today's two lanes", undefined],
    ["every state at once", ALL_STATES_SOURCES],
  ])("keeps the strip within 18 words at rest (%s)", (_label, sources) => {
    if (sources) {
      state.query = loaded(explanation({ result: { sources, lanes: [] } }));
    }
    renderPage();
    expect(wordsIn(strip())).toBeGreaterThan(0);
    expect(wordsIn(strip())).toBeLessThanOrEqual(18);
  });

  it("opens the legend from a button, so the keyboard reaches it", async () => {
    renderPage();
    fireEvent.mouseOver(
      screen.getByRole("button", { name: "What the marks mean" }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Every source, and what we found.");
    // Not-connected sources are in the legend, so it does not claim that
    // every source was read.
    expect(tip).not.toHaveTextContent(/we read/);
    expect(tip).toHaveTextContent("Not connected");
  });
});

describe("The verdict", () => {
  it("puts how sure only in the headline's ⓘ, not next to the headline", () => {
    renderPage();
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      "Prompt v2.4 · 30 of 31 points",
    );
    expect(screen.getByTestId("why-headline")).not.toHaveTextContent("Likely");
    expect(screen.queryByTestId("why-confidence")).toBeNull();
  });

  it("says Likely and why in the ⓘ, even if the snapshot says more", async () => {
    state.query = loaded(
      explanation({
        result: { confidence: "very_likely", confidence_capped_by: [] },
      }),
    );
    renderPage();
    const tip = await howWeKnow();
    expect(
      within(tip).getByText("Likely · 6 sources not connected"),
    ).toBeInTheDocument();
  });

  it("lists only the checks that ran, after the sentence", async () => {
    renderPage();
    const tip = await howWeKnow();
    expect(tip).toHaveTextContent(/caused almost all of the drop/);
    expect(tip).toHaveTextContent("Timing fits · Passed");
    expect(tip).toHaveTextContent("Same days, side by side · Passed");
    expect(tip).not.toHaveTextContent("Replay");
  });

  it("says Very likely only when every lane was checked", async () => {
    const connected = ALL_STATES_SOURCES.map((s) =>
      s.state === "not_connected" ? { ...s, state: "no_change" } : s,
    );
    state.query = loaded(
      explanation({
        result: {
          sources: connected,
          lanes: [],
          confidence: "very_likely",
          confidence_capped_by: [],
        },
      }),
    );
    renderPage();
    const tip = await howWeKnow();
    expect(within(tip).getByText("Very likely")).toBeInTheDocument();
  });

  it("says No verdict for a saved snapshot without a headline", () => {
    state.query = loaded(
      explanation({ result: { verdict: { kind: "cause", headline: "" } } }),
    );
    renderPage();
    expect(screen.getByRole("heading", { level: 3 })).toHaveTextContent(
      /^No verdict$/,
    );
  });

  it("asks the question as the page's section heading, under the hub's title", () => {
    renderPage();
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did Task completion drop?",
      }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-delta")).toHaveTextContent("61%↓31 points");
    expect(
      screen.getByRole("link", { name: "Back to Reports" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/reports");
  });

  it("says when its numbers are from, and when the change recovered", () => {
    state.query = loaded(
      explanation({
        truth_status: "recovered",
        recovered_at: "2026-12-03T05:00:00+00:00",
      }),
    );
    renderPage();
    expect(screen.getByTestId("why-scope-snapshot")).toHaveTextContent(
      "Numbers as of Dec 2, 00:00 UTC",
    );
    expect(screen.getByTestId("why-scope-recovered")).toHaveTextContent(
      "Recovered on Dec 3",
    );
  });

  it("says nothing about recovery while the change still holds", () => {
    renderPage();
    expect(screen.queryByTestId("why-scope-recovered")).toBeNull();
  });

  it("shows the window's last day, not the exclusive end", () => {
    renderPage();
    expect(screen.getByTestId("why-scope-window")).toHaveTextContent(
      /^Nov 18 – Dec 1$/,
    );
  });

  it("keeps a window that ends mid-day on that day", () => {
    state.query = loaded(
      explanation({
        request: {
          ...explanation().request,
          window: {
            start: "2026-11-18T00:00:00+00:00",
            end: "2026-12-01T12:00:00+00:00",
            bucket: "hour",
          },
        },
      }),
    );
    renderPage();
    expect(screen.getByTestId("why-scope-window")).toHaveTextContent(
      /^Nov 18 – Dec 1$/,
    );
  });

  it("writes when the numbers are from as small text, not as a chip", () => {
    renderPage();
    const note = screen.getByTestId("why-scope-snapshot");
    expect(note.closest(".MuiChip-root")).toBeNull();
    expect(screen.getByTestId("why-scope-window")).toHaveClass("MuiChip-root");
  });

  it("names the slowest 1 in 20, never p95", () => {
    state.query = loaded(
      explanation({
        label: "p95 latency",
        request: {
          metric: { type: "system_metric", id: "latency_p95" },
          label: "p95 latency",
          window: {},
        },
        result: {
          series: {
            unit: "ms",
            points: [
              { t: "2026-11-23T00:00:00+00:00", value: 900 },
              { t: "2026-11-26T00:00:00+00:00", value: 1300 },
            ],
          },
          change: {
            onset: { t: "2026-11-24T22:00:00+00:00", delta: 400 },
            segments: [{ mean: 900 }],
            is_noise: false,
          },
        },
      }),
    );
    renderPage();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Why did latency (slowest 1 in 20) rise?",
      }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-scope-measure")).toHaveTextContent(
      "latency (slowest 1 in 20)",
    );
    expect(document.body).not.toHaveTextContent(/\bp95\b/);
  });
});

describe("The number tiles", () => {
  it("shows the chance of noise and the likely range within 10 words", () => {
    renderPage();
    const tiles = screen.getByTestId("why-number-tiles");
    expect(within(tiles).getByText("< 1 in 10,000")).toBeInTheDocument();
    expect(within(tiles).getByText("±2.4 points")).toBeInTheDocument();
    expect(within(tiles).getByText("Chance of noise")).toBeInTheDocument();
    expect(wordsIn(tiles)).toBeLessThanOrEqual(10);
  });

  it("gives each tile an ⓘ with its method", async () => {
    renderPage();
    const tiles = screen.getByTestId("why-number-tiles");
    fireEvent.mouseOver(
      within(tiles).getByRole("button", {
        name: "How we work out the chance of noise",
      }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "How often normal ups and downs alone would make a gap this big.",
    );
    expect(
      within(tiles).getByRole("button", {
        name: "How we work out the likely range",
      }),
    ).toBeInTheDocument();
  });

  it("shows no tiles when the run measured no odds", () => {
    state.query = loaded(explanation({ result: { odds: null } }));
    renderPage();
    expect(screen.queryByTestId("why-number-tiles")).toBeNull();
  });
});

describe("The fork chart", () => {
  it("draws the two levels with faint ranges, and the rollout", () => {
    renderPage();
    const { options, series, type } = state.apex.at(-1);
    expect(type).toBe("rangeArea");
    expect(series.map((s) => s.type)).toEqual([
      "rangeArea",
      "rangeArea",
      "line",
      "line",
      "line",
    ]);
    expect(options.fill.opacity.slice(0, 2)).toEqual([0.08, 0.08]);
    const rollout = options.annotations.xaxis.find((a) => a.x2);
    expect(rollout.label.text).toBe("84% rolled out");
    const legend = screen.getByTestId("why-fork-legend");
    expect(within(legend).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(legend).getByText("55%")).toBeInTheDocument();
    expect(within(legend).getByText("Other versions")).toBeInTheDocument();
    expect(within(legend).getByText("91%")).toBeInTheDocument();
  });

  it("keeps span text out of the chart's series names, which the tooltip can write as HTML", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          events: base.events.map((event) =>
            event.id === PROMPT_EVENT ? { ...event, label: hostile } : event,
          ),
        },
      }),
    );
    renderPage();
    const { series } = state.apex.at(-1);
    expect(series).toHaveLength(5);
    for (const { name } of series) {
      expect(name).not.toContain(hostile);
      expect(name).not.toMatch(/[<>]/);
    }
    // The label still reaches the legend, as React text.
    expect(
      within(screen.getByTestId("why-fork-legend")).getByText(hostile),
    ).toBeInTheDocument();
  });

  it("uses the shared axis colours and the page's UTC time", () => {
    renderPage();
    const { options } = state.apex.at(-1);
    expect(options.chart.foreColor).toBe(theme.palette.text.secondary);
    expect(options.grid.borderColor).toBe(theme.palette.divider);
    const when = options.tooltip.x.formatter;
    expect(when(Date.parse("2026-11-24T22:00:00+00:00"))).toBe(
      "Nov 24, 22:00 UTC",
    );
    expect(when(undefined)).toBe("");
  });
});

describe("A chip's popover", () => {
  it("shows the cause, when it landed and the two groups", () => {
    renderPage();
    const chip = screen.getByRole("button", { name: "Prompts, Cause" });
    expect(chip).toHaveAttribute("aria-haspopup", "dialog");
    expect(chip).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(chip);
    expect(chip).toHaveAttribute("aria-expanded", "true");
    const popover = screen.getByTestId("why-chip-popover");
    expect(
      within(popover).getByText("Prompt v2.4 · Nov 24, 22:10 UTC"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("dialog", { name: "Prompt v2.4 · Nov 24, 22:10 UTC" }),
    ).toContainElement(popover);
    expect(within(popover).getByText("Other versions")).toBeInTheDocument();
    expect(
      within(popover).queryByRole("button", { name: "Check it" }),
    ).toBeNull();
  });

  it("offers Check it, not yet available, on a change nobody checked", () => {
    state.query = loaded(
      explanation({ result: { sources: ALL_STATES_SOURCES, lanes: [] } }),
    );
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "KB (Knowledge base), Not checked" }),
    );
    const popover = screen.getByTestId("why-chip-popover");
    expect(
      within(popover).getByTestId("why-mini-timeline"),
    ).toBeInTheDocument();
    expect(
      within(popover).getByRole("button", { name: "Check it" }),
    ).toBeDisabled();
    // The reason for the disabled button is reachable by keyboard.
    expect(within(popover).getByTestId("why-check-it")).toHaveAttribute(
      "tabindex",
      "0",
    );
  });

  it("says a lane with no data source is not connected", () => {
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Gateway, Not connected" }),
    );
    expect(
      screen.getByText("No data source is connected for this yet."),
    ).toBeInTheDocument();
  });
});

describe("Events", () => {
  it("records one view and each chip opened, with ids and fixed words only", () => {
    const { rerender } = renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Prompts, Cause" }));
    rerender(pageTree());
    const calls = vi.mocked(trackEvent).mock.calls;
    expect(
      calls.filter(([name]) => name === Events.whyExplainerViewed),
    ).toEqual([
      [
        Events.whyExplainerViewed,
        {
          project_id: "p1",
          explanation_id: "e1",
          verdict_kind: "cause",
          family: "agent",
          confidence: "likely",
        },
      ],
    ]);
    expect(calls.filter(([name]) => name === Events.whyChipOpened)).toEqual([
      [
        Events.whyChipOpened,
        {
          project_id: "p1",
          explanation_id: "e1",
          source: "prompt",
          state: "cause",
        },
      ],
    ]);
    // No session text: not the question, the headline, a label or an id of
    // a change (which carries the version and the model).
    const sent = JSON.stringify(calls.map(([, properties]) => properties));
    for (const text of [
      "Task completion",
      "Prompt v2.4",
      "30 of 31",
      "claude-haiku",
      PROMPT_EVENT,
      "caused almost all",
    ]) {
      expect(sent).not.toContain(text);
    }
  });

  it("records no view while the explanation is still being built", () => {
    state.query = loaded(explanation({ status: "running" }));
    renderPage();
    expect(trackEvent).not.toHaveBeenCalled();
  });
});

describe("States", () => {
  it.each([
    [
      "loading",
      () =>
        screen.getByRole("progressbar", { name: "Loading the explanation" }),
    ],
    ["error", () => screen.getByText("Could not load this explanation")],
    ["empty", () => screen.getByText("Nothing to explain")],
  ])(
    "previews the %s state with ?state=, without reading the API",
    (preview, find) => {
      renderPage(`${URL}?state=${preview}`);
      expect(find()).toBeInTheDocument();
      expect(state.fetches).toBe(0);
      expect(
        screen.queryByRole("list", { name: "Sources checked" }),
      ).toBeNull();
    },
  );

  it("shows the loader while the explanation is still being read", () => {
    state.query = {
      data: undefined,
      error: null,
      isError: false,
      isPending: true,
      refetch: vi.fn(),
    };
    renderPage();
    expect(
      screen.getByRole("progressbar", { name: "Loading the explanation" }),
    ).toBeInTheDocument();
    expect(state.fetches).toBeGreaterThan(0);
    expect(screen.queryByText("Nothing to explain")).toBeNull();
    expect(screen.queryByRole("list", { name: "Sources checked" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it("shows the loader, reads nothing and stays off the 404, while the flag is pending", () => {
    state.flag = { enabled: false, ready: false };
    renderPage();
    expect(
      screen.getByRole("progressbar", { name: "Loading" }),
    ).toBeInTheDocument();
    expect(state.fetches).toBe(0);
    expect(screen.queryByText("not found page")).toBeNull();
    expect(screen.queryByRole("list", { name: "Sources checked" })).toBeNull();
  });

  it("reads the API for a ?state= value it does not preview", () => {
    renderPage(`${URL}?state=foo`);
    expect(state.fetches).toBeGreaterThan(0);
    expect(strip()).toBeInTheDocument();
  });

  it("shows the run's progress while it works", () => {
    state.query = loaded(
      explanation({ status: "running", progress: { step: 3, steps: 7 } }),
    );
    renderPage();
    expect(
      screen.getByRole("progressbar", {
        name: "Working out why it changed, step 3 of 7",
      }),
    ).toBeInTheDocument();
  });

  it("offers a retry when a read fails while the run is still working", () => {
    state.query = failed(500, explanation({ status: "running" }));
    renderPage();
    expect(screen.queryByRole("progressbar")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
  });

  it("shows the run's own words when it failed", () => {
    state.query = loaded(
      explanation({
        status: "failed",
        error: "The analytics store is not reachable.",
      }),
    );
    renderPage();
    expect(
      screen.getByText("Could not explain this change"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The analytics store is not reachable."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "License settings" })).toBeNull();
  });

  it("leads a run refused for its licence to the License settings", () => {
    state.query = loaded(
      explanation({
        status: "failed",
        error: "Insights is not in this license.",
        error_code: "license",
      }),
    );
    renderPage();
    expect(
      screen.getByRole("link", { name: "License settings" }),
    ).toHaveAttribute("href", "/dashboard/settings/ee-licenses");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("has no License settings to offer on the hosted app", () => {
    state.deployment = { isCloud: true };
    state.query = loaded(
      explanation({ status: "failed", error_code: "license" }),
    );
    renderPage();
    expect(screen.queryByRole("link", { name: "License settings" })).toBeNull();
  });

  it("offers a retry for a failed read, and none for a missing explanation", () => {
    state.query = failed(500);
    const { unmount } = renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.query.refetch).toHaveBeenCalledTimes(1);
    unmount();

    state.query = failed(404);
    renderPage();
    expect(
      screen.getByText(
        "This explanation doesn't exist or you don't have access",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it.each([400, 401])("offers no retry for a read refused with %s", (code) => {
    state.query = failed(code);
    renderPage();
    expect(
      screen.getByText("Could not load this explanation"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("names the licence for a read refused with 402", () => {
    state.query = failed(402);
    renderPage();
    expect(
      screen.getByText(
        "Insights is not in your organization's plan or license",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(
      screen.getByRole("link", { name: "License settings" }),
    ).toBeInTheDocument();
  });

  it("shows the empty state for a completed run that saved nothing", () => {
    state.query = loaded({ ...explanation(), result: {} });
    renderPage();
    expect(screen.getByText("Nothing to explain")).toBeInTheDocument();
  });

  it("shows the empty state, not a loader, for a read that returned nothing", () => {
    state.query = loaded(null);
    renderPage();
    expect(screen.getByText("Nothing to explain")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("moves a link with another project to the explanation's own project", () => {
    renderPage("/dashboard/insights/p2/reports/why/e1");
    expect(
      screen.getByRole("link", { name: "Back to Reports" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/reports");
    const views = vi
      .mocked(trackEvent)
      .mock.calls.filter(([name]) => name === Events.whyExplainerViewed);
    expect(views).toHaveLength(1);
    expect(views[0][1].project_id).toBe("p1");
  });

  it("sends the page to the 404 when the flag is off", () => {
    setWhyExplainerOverride(false);
    renderPage();
    expect(screen.getByText("not found page")).toBeInTheDocument();
    expect(state.fetches).toBe(0);
  });
});

describe("Share", () => {
  const SESSION = "SESSION-TEXT refund for order 4411";

  it("copies a three-line summary with the page's link", async () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Summary copied", {
        variant: "success",
      }),
    );
    const [text] = vi.mocked(copyToClipboard).mock.calls[0];
    const lines = text.split("\n");
    expect(lines).toHaveLength(3);
    expect(lines[0]).toBe("Why did Task completion drop?");
    expect(lines[1]).toBe("Prompt v2.4 · 30 of 31 points · Likely");
    expect(lines[2]).toMatch(/\/dashboard\/insights\/p1\/reports\/why\/e1$/);
  });

  it("copies no session text", async () => {
    const base = explanation().result;
    state.query = loaded(
      explanation({
        result: {
          verdict: { ...base.verdict, sentence: SESSION },
          example_pair: {
            before: { label: "a", turns: [{ role: "user", text: SESSION }] },
            after: { label: "b", turns: [{ role: "agent", text: SESSION }] },
          },
        },
      }),
    );
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() => expect(copyToClipboard).toHaveBeenCalledTimes(1));
    expect(vi.mocked(copyToClipboard).mock.calls[0][0]).not.toContain(
      "SESSION-TEXT",
    );
  });

  it("says when the summary could not be copied", async () => {
    vi.mocked(copyToClipboard).mockResolvedValue(false);
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Share" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Could not copy the summary",
        { variant: "error" },
      ),
    );
  });

  it("is not offered before the explanation has an answer", () => {
    state.query = loaded(explanation({ status: "running" }));
    renderPage();
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
  });
});
