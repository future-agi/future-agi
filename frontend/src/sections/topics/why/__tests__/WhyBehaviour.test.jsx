import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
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

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords } from "../whyApi";
import WhyPage from "../WhyPage";
import { PROMPT_EVENT, explanation } from "./whyFixtures";
import {
  AFTER_TRACE,
  BEFORE_TRACE,
  EXAMPLE_PAIR,
  FLIPS,
  LONG_PATH,
  PATH,
  ROWS,
  STAGE_EXAMPLE_PAIR,
  STAGE_FLIPS,
  behaviour,
} from "./whyBehaviourFixtures";

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

// The default explanation (Prompt v2.4 caused a drop in an eval) with the
// given result fields on top.
const withResult = (result) => loaded(explanation({ result }));

// Stands in for the trace page an example side opens.
function TracePage() {
  const { observeId, traceId } = useParams();
  return <div data-testid="trace-page">{`${observeId} ${traceId}`}</div>;
}

// The page reads its release markers and the changed prompt's version
// through react-query.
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
              path="/dashboard/observe/:observeId/trace/:traceId"
              element={<TracePage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

// MUI opens a tooltip after a delay. Allow for the first portal render
// when this whole-page fixture runs alongside the other chart suites.
const tooltip = () => screen.findByRole("tooltip", {}, { timeout: 3000 });
const section = () => screen.getByTestId("why-behaviour");
const rowList = () =>
  screen.getByRole("list", { name: "Measures, without and with the change" });
const rows = () => within(rowList()).getAllByRole("listitem");
const pathList = (side) =>
  screen.getByRole("list", { name: `${side}, most common path` });

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  state.query = withResult({ behaviour: behaviour() });
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("The behaviour rows", () => {
  it("says a topic's change was read across every topic's runs", () => {
    state.query = withResult({ behaviour: behaviour({ across: "project" }) });
    renderPage();
    expect(section()).toHaveTextContent(
      "Across every topic's runs, with and without it",
    );
  });

  it("says a topic's pairs are its own sessions", () => {
    state.query = withResult({
      behaviour: behaviour({ across: "project", pairs_across: "topic" }),
    });
    renderPage();
    expect(section()).toHaveTextContent(
      "Rows across every topic's runs; pairs from this topic",
    );
  });

  it("names the paths, not rows it does not show, in a topic's caption", () => {
    // Rows that say nothing are left out; the caption names what is left.
    state.query = withResult({
      behaviour: behaviour({
        across: "project",
        pairs_across: "topic",
        summary: { rows: [] },
      }),
    });
    renderPage();
    expect(section()).toHaveTextContent(
      "Paths across every topic's runs; pairs from this topic",
    );
    expect(section()).not.toHaveTextContent("Rows across");
  });

  it("colours only the row with the largest standardised change", () => {
    // Out of order: the page finds the largest change itself.
    state.query = withResult({
      behaviour: behaviour({ summary: { rows: [...ROWS].reverse() } }),
    });
    renderPage();
    const hot = rows().filter((row) => row.dataset.hot === "true");
    expect(hot).toHaveLength(1);
    expect(hot[0]).toBe(rows()[0]);
    expect(hot[0]).toHaveAttribute("data-key", "tool:reminder.create");
    expect(within(hot[0]).getByTestId("why-dumbbell-with")).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    expect(within(rows()[1]).getByTestId("why-dumbbell-with")).toHaveStyle({
      backgroundColor: theme.palette.text.tertiary,
    });
    expect(
      within(hot[0]).getByTestId("why-behaviour-values"),
    ).toHaveTextContent("0.92 → 0.04");
  });

  it("names both sides with their values in the row's tooltip", async () => {
    renderPage();
    fireEvent.mouseOver(rows()[0]);
    // The tooltip spells the unit out; the row prints it short on its last
    // value, so a per-run count is not read as a total.
    expect(await tooltip()).toHaveTextContent(
      "reminder.create, calls per run · Other versions 0.92 · Prompt v2.4 0.04",
    );
    expect(
      within(rows()[0]).getByTestId("why-behaviour-values"),
    ).toHaveTextContent(/^0\.92 → 0\.04\/run$/);
    expect(
      within(rows()[2]).getByTestId("why-behaviour-values"),
    ).toHaveTextContent(/^182 → 121$/);
  });

  it("gives the coloured row no failure colour when the metric has no better side", () => {
    state.query = loaded(
      explanation({
        request: {
          metric: { type: "system_metric", id: "span_count" },
          label: "Spans",
          window: {},
        },
        result: { behaviour: behaviour() },
      }),
    );
    renderPage();
    expect(within(rows()[0]).getByTestId("why-dumbbell-with")).toHaveStyle({
      backgroundColor: theme.palette.text.primary,
    });
  });

  it("leaves out rows of which none moved clearly, leading with the path", () => {
    state.query = withResult({
      behaviour: behaviour({
        summary: {
          rows: ROWS.map((row, i) => ({ ...row, change: i ? null : 0.05 })),
        },
      }),
    });
    renderPage();
    // None reaches a small effect: no row is coloured, so none is shown.
    expect(
      screen.queryByRole("list", {
        name: "Measures, without and with the change",
      }),
    ).toBeNull();
    expect(pathList("Prompt v2.4")).toBeInTheDocument();
  });

  it("says nothing moved clearly when no row did and there is no path", () => {
    state.query = withResult({
      behaviour: behaviour({
        summary: {
          rows: ROWS.map((row) => ({ ...row, change: 0.01 })),
          path: null,
        },
      }),
    });
    renderPage();
    expect(screen.getByTestId("why-behaviour-reason")).toHaveTextContent(
      "Nothing the runs do moved clearly",
    );
  });

  it("shows three rows and puts the rest behind +n more", () => {
    renderPage();
    expect(rows()).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "+2 more" }));
    expect(rows()).toHaveLength(5);
    expect(rows()[4]).toHaveTextContent("2.1% → 2.3%");
    fireEvent.click(screen.getByRole("button", { name: "Show less" }));
    expect(rows()).toHaveLength(3);
  });

  it("shows a side with no value as a dash and draws no dots for it", () => {
    state.query = withResult({
      behaviour: behaviour({
        summary: {
          rows: [
            { ...ROWS[2], a: null, change: null },
            ROWS[1],
            { key: "empty", label: "Nothing", a: null, b: null },
          ],
        },
      }),
    });
    renderPage();
    expect(rows()).toHaveLength(2);
    expect(rows()[0]).toHaveAttribute("data-key", "llm_calls");
    expect(rows()[0]).toHaveAttribute("data-hot", "true");
    expect(
      within(rows()[1]).getByTestId("why-behaviour-values"),
    ).toHaveTextContent("– → 121");
    expect(within(rows()[1]).queryByTestId("why-dumbbell-with")).toBeNull();
  });

  it("cuts a long label to three words, with the full name in its tooltip", async () => {
    const label = "Calls to the refund lookup service";
    state.query = withResult({
      behaviour: behaviour({ summary: { rows: [{ ...ROWS[0], label }] } }),
    });
    renderPage();
    expect(rows()[0]).toHaveTextContent("Calls to the…");
    expect(rows()[0]).not.toHaveTextContent("lookup service");
    fireEvent.mouseOver(rows()[0]);
    expect(await tooltip()).toHaveTextContent(label);
  });
});

describe("The top path", () => {
  it("shows a step only one side takes as a ghost pill on the other", () => {
    renderPage();
    const ghost = within(pathList("Prompt v2.4")).getByRole("listitem", {
      name: "reminder.create, not called",
    });
    expect(ghost).toHaveAttribute("data-ghost", "true");
    const pill = ghost.querySelector(".MuiChip-root");
    expect(pill).toHaveClass("MuiChip-outlined");
    expect(pill).toHaveStyle({
      borderStyle: "dashed",
      color: theme.palette.text.tertiary,
    });

    const taken = within(pathList("Other versions")).getByRole("listitem", {
      name: "reminder.create",
    });
    expect(taken).toHaveAttribute("data-ghost", "false");
    expect(taken.querySelector(".MuiChip-root")).toHaveClass("MuiChip-filled");
    // Only that step is a ghost.
    const ghosts = screen
      .getAllByRole("listitem")
      .filter((item) => item.dataset.ghost === "true");
    expect(ghosts).toHaveLength(1);
  });

  it("shows each side's share of its runs, and says what it is in a tooltip", async () => {
    renderPage();
    const [without, withIt] = screen.getAllByTestId("why-path-row");
    expect(within(withIt).getByText("71%")).toBeInTheDocument();
    fireEvent.mouseOver(within(without).getByText("64%"));
    expect(await tooltip()).toHaveTextContent(
      "64% of Other versions runs follow this exact path",
    );
  });

  it("shows the rows alone when no two runs share a path", () => {
    state.query = withResult({
      behaviour: behaviour({ summary: { path: null } }),
    });
    renderPage();
    expect(rows()).toHaveLength(3);
    expect(screen.queryByTestId("why-path-diff")).toBeNull();
    expect(screen.queryByRole("button", { name: "Top path" })).toBeNull();
  });

  it("folds a path too long for the word cap behind one button", async () => {
    state.query = withResult({
      behaviour: behaviour({ summary: { path: LONG_PATH } }),
    });
    renderPage();
    expect(screen.queryByTestId("why-path-diff")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Top path" }));
    const items = within(pathList("Other versions")).getAllByRole("listitem");
    expect(items.filter((item) => item.dataset.ghost)).toHaveLength(8);
    // The stage cut this path: the row says more steps follow, and its share
    // is of the runs that begin with these steps.
    expect(items.at(-1)).toHaveAccessibleName("More steps follow");
    fireEvent.mouseOver(screen.getByText("30%"));
    expect(await tooltip()).toHaveTextContent(
      "30% of Other versions runs begin with these steps",
    );
  });

  it("keeps the Top path button in place, with focus, to fold it again", () => {
    state.query = withResult({
      behaviour: behaviour({ summary: { path: LONG_PATH } }),
    });
    renderPage();
    const button = screen.getByRole("button", { name: "Top path" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-expanded", "true");
    const path = screen.getByTestId("why-path-diff");
    expect(path).toHaveAttribute("id", button.getAttribute("aria-controls"));
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("why-path-diff")).toBeNull();
  });

  it("lets the keyboard reach a step name cut short, and only that one", () => {
    const name = "look up the refund order";
    state.query = withResult({
      behaviour: behaviour({
        summary: {
          path: {
            ...PATH,
            a: { ...PATH.a, steps: [{ name }, ...PATH.a.steps] },
          },
        },
      }),
    });
    renderPage();
    const list = pathList("Other versions");
    const chipOf = (item) => item.querySelector(".MuiChip-root");
    const cut = within(list).getByRole("listitem", { name });
    expect(cut).toHaveTextContent("look up the…");
    expect(chipOf(cut)).toHaveAttribute("tabindex", "0");
    const whole = within(list).getByRole("listitem", { name: "order.lookup" });
    expect(chipOf(whole)).not.toHaveAttribute("tabindex");
  });

  it.each([
    ["the saved path", undefined],
    ["a path too long to show", LONG_PATH],
    [
      "long labels everywhere",
      LONG_PATH,
      ROWS.map((row) => ({ ...row, label: `${row.label} of every run here` })),
    ],
  ])(
    "keeps the rows and the path within 35 words at rest (%s)",
    (_l, path, rowsIn) => {
      const summary = {};
      if (path) summary.path = path;
      if (rowsIn) summary.rows = rowsIn;
      state.query = withResult({ behaviour: behaviour({ summary }) });
      renderPage();
      const block = screen.getByTestId("why-behaviour-block");
      expect(wordsIn(block)).toBeGreaterThan(0);
      expect(wordsIn(block)).toBeLessThanOrEqual(35);
    },
  );
});

describe("The section", () => {
  it.each([
    ["two changes at once", { kind: "overlap" }, "What runs do differently"],
    [
      "a new eval",
      { family: "measurement" },
      "What the new eval does differently",
    ],
    ["a change to the agent", {}, "What the agent does differently"],
  ])("is titled for %s", (_l, { kind, family }, title) => {
    const base = explanation().result;
    state.query = withResult({
      behaviour: behaviour(),
      ...(kind && { verdict: { ...base.verdict, kind } }),
      ...(family && { family }),
    });
    renderPage();
    expect(
      within(section()).getByRole("heading", { level: 3, name: title }),
    ).toBeInTheDocument();
    expect(rows()).toHaveLength(3);
  });

  it("starts folded to its title row on a new mix of requests", () => {
    state.query = withResult({ family: "users", behaviour: behaviour() });
    renderPage();
    expect(
      within(section()).getByRole("heading", {
        level: 3,
        name: "How new requests differ",
      }),
    ).toBeInTheDocument();
    const show = within(section()).getByRole("button", {
      name: "Show How new requests differ",
    });
    expect(show).toHaveAttribute("aria-expanded", "false");
    expect(within(section()).queryByRole("list")).toBeNull();
    expect(wordsIn(section())).toBeLessThanOrEqual(4);

    fireEvent.click(show);
    expect(
      within(section()).getByRole("button", {
        name: "Hide How new requests differ",
      }),
    ).toHaveAttribute("aria-expanded", "true");
    expect(rows()).toHaveLength(3);
  });

  it("writes a mix of requests' values as groups, within 35 words", () => {
    state.query = withResult({ family: "users", behaviour: behaviour() });
    renderPage();
    fireEvent.click(
      within(section()).getByRole("button", {
        name: "Show How new requests differ",
      }),
    );
    expect(
      within(rows()[0]).getByTestId("why-behaviour-values"),
    ).toHaveTextContent("0.92 vs 0.04");
    const block = screen.getByTestId("why-behaviour-block");
    expect(wordsIn(block)).toBeLessThanOrEqual(35);
  });

  it.each([
    ["the snapshot has no behaviour part", {}],
    [
      "there was no change to read it on",
      { behaviour: { event_id: null, summary: null, reason: "no_lead" } },
    ],
    [
      "nothing really changed",
      {
        family: "noise",
        verdict: { kind: "noise", headline: "Normal ups and downs" },
        behaviour: behaviour(),
      },
    ],
    [
      "the verdict names no kind of change",
      { family: null, behaviour: behaviour() },
    ],
  ])("is not drawn when %s", (_l, result) => {
    state.query = withResult(result);
    renderPage();
    expect(screen.queryByTestId("why-behaviour")).toBeNull();
    expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(1);
  });

  it.each([
    [
      behaviour({
        summary: { rows: null, path: null, reason: "too_few_traces" },
      }),
      "Too few runs on the same days",
    ],
    [
      behaviour({
        summary: { rows: null, path: null, reason: "no_same_days" },
      }),
      "No day had runs on both sides",
    ],
    [
      { event_id: PROMPT_EVENT, summary: null, reason: "unavailable" },
      "Traces could not be read",
    ],
    [
      { event_id: PROMPT_EVENT, summary: null, reason: "not_found" },
      "The changed version is no longer there",
    ],
    [
      behaviour({ summary: { rows: [], path: null, reason: null } }),
      "No runs to compare",
    ],
  ])("says in a few words why it has nothing to compare (%#)", (part, text) => {
    state.query = withResult({ behaviour: part });
    renderPage();
    expect(screen.getByTestId("why-behaviour-reason")).toHaveTextContent(
      new RegExp(`^${text}$`),
    );
    expect(
      screen.queryByRole("list", {
        name: "Measures, without and with the change",
      }),
    ).toBeNull();
  });
});

describe("The flip bar and the example pair", () => {
  it("draws neither when the snapshot saved no counts and no example", () => {
    renderPage();
    expect(section()).toBeInTheDocument();
    expect(screen.queryByTestId("why-flip-bar")).toBeNull();
    expect(screen.queryByTestId("why-example-pair")).toBeNull();
  });

  it("draws the flip bar from the saved counts", async () => {
    state.query = withResult({ behaviour: behaviour(), flips: FLIPS });
    renderPage();
    const bar = screen.getByTestId("why-flip-bar");
    expect(within(bar).getByText("200 matched pairs")).toBeInTheDocument();
    expect(
      within(bar).getByRole("img", {
        name: "61 worse, 4 better, 135 unchanged",
      }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-flip-worse")).toHaveTextContent("61 worse");
    // The legend says "same" as the design's does; the bar's name says
    // "unchanged" for a screen reader.
    expect(screen.getByTestId("why-flip-same")).toHaveTextContent("135 same");
    expect(bar.querySelector('[data-part="worse"]')).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    // "Unchanged" is a visible neutral, and each legend item has a swatch.
    expect(bar.querySelector('[data-part="same"]')).toHaveStyle({
      backgroundColor: theme.palette.text.disabled,
    });
    expect(screen.getByTestId("why-flip-swatch-worse")).toHaveStyle({
      backgroundColor: theme.palette.status.danger.solid,
    });
    expect(screen.getByTestId("why-flip-swatch-same")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    fireEvent.mouseOver(
      within(bar).getByRole("button", {
        name: "What the pairs were matched on",
      }),
    );
    expect(await tooltip()).toHaveTextContent(
      "Matched on same kind of request, same tool reply. Worse: the new side failed. Better: the old side failed.",
    );
  });

  it("draws a topic release's own matched sessions as the flip bar", async () => {
    // A release a topic's sessions kept: no rows or path, only the topic's
    // matched pairs, as the behaviour stage saves them.
    state.query = withResult({
      behaviour: {
        event_id: "release:r1",
        reason: null,
        pairs_across: "topic",
        summary: {
          a: { label: "Other releases" },
          b: { label: "Prompt v2.4" },
          rows: null,
          path: null,
          traces: null,
          reason: null,
          flips: {
            worse: 31,
            better: 4,
            same: 165,
            matched_on: "same day, topic and model",
          },
          example_pair: null,
          pairs_reason: null,
        },
      },
    });
    renderPage();
    const bar = screen.getByTestId("why-flip-bar");
    expect(within(bar).getByText("200 matched pairs")).toBeInTheDocument();
    expect(
      within(bar).getByRole("img", {
        name: "31 worse, 4 better, 165 unchanged",
      }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("why-flip-same")).toHaveTextContent("165 same");
    expect(screen.queryByRole("list", { name: /Measures/ })).toBeNull();
    fireEvent.mouseOver(
      within(bar).getByRole("button", {
        name: "What the pairs were matched on",
      }),
    );
    expect(await tooltip()).toHaveTextContent(
      "Matched on same day, topic and model.",
    );
  });

  it("says what worse means on a new eval's bar, even with no match note", async () => {
    state.query = withResult({
      family: "measurement",
      behaviour: behaviour(),
      flips: { ...FLIPS, matched_on: "" },
    });
    renderPage();
    fireEvent.mouseOver(
      within(screen.getByTestId("why-flip-bar")).getByRole("button", {
        name: "What the pairs were matched on",
      }),
    );
    expect(await tooltip()).toHaveTextContent(
      "Worse: fails only under the new eval. Better: fails only under the old one.",
    );
  });

  it("draws a new eval's flip bar as runs re-scored, in neutral fills", () => {
    state.query = withResult({
      family: "measurement",
      behaviour: behaviour(),
      flips: FLIPS,
    });
    renderPage();
    const bar = screen.getByTestId("why-flip-bar");
    expect(
      within(bar).getByText("200 runs re-scored with both versions"),
    ).toBeInTheDocument();
    expect(within(bar).queryByText("200 matched pairs")).toBeNull();
    expect(bar.querySelector('[data-part="worse"]')).toHaveStyle({
      backgroundColor: theme.palette.text.secondary,
    });
    expect(bar.querySelector('[data-part="better"]')).toHaveStyle({
      backgroundColor: theme.palette.text.tertiary,
    });
  });

  it.each([
    // The saved rows and path with the flip bar would come to 37 words.
    ["the saved rows and path", "agent", undefined],
    ["a new eval's longer heading", "measurement", undefined],
    [
      "long labels everywhere on a new eval",
      "measurement",
      ROWS.map((row) => ({ ...row, label: `${row.label} of every run here` })),
    ],
  ])(
    "keeps the rows, the path and the flip bar within 35 words at rest (%s)",
    (_l, family, rowsIn) => {
      state.query = withResult({
        family,
        behaviour: behaviour({ summary: rowsIn ? { rows: rowsIn } : {} }),
        flips: FLIPS,
      });
      renderPage();
      const words =
        wordsIn(screen.getByTestId("why-behaviour-block")) +
        wordsIn(screen.getByTestId("why-flip-bar"));
      expect(words).toBeLessThanOrEqual(35);
      // The path folds behind its button; the rows and the bar stay whole.
      expect(screen.getByRole("button", { name: "Top path" })).toBeVisible();
      expect(screen.queryByTestId("why-path-diff")).toBeNull();
      expect(rows()).toHaveLength(3);
      expect(screen.getByTestId("why-flip-same")).toHaveTextContent("135 same");
    },
  );

  it.each([
    ["a cause", "agent"],
    ["a new eval's longer heading", "measurement"],
  ])(
    "keeps the path open beside the flip bar when all of it fits (%s)",
    (_l, family) => {
      // One row and the saved path leave room for the whole flip bar.
      state.query = withResult({
        family,
        behaviour: behaviour({ summary: { rows: [ROWS[0]] } }),
        flips: FLIPS,
      });
      renderPage();
      expect(screen.getByTestId("why-flip-bar")).toBeInTheDocument();
      expect(screen.getByTestId("why-path-diff")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Top path" })).toBeNull();
      const words =
        wordsIn(screen.getByTestId("why-behaviour-block")) +
        wordsIn(screen.getByTestId("why-flip-bar"));
      expect(words).toBeLessThanOrEqual(35);
    },
  );

  it("draws the flip bar even when the snapshot has no behaviour rows", () => {
    state.query = withResult({ flips: FLIPS });
    renderPage();
    expect(section()).toBeInTheDocument();
    expect(screen.getByTestId("why-flip-bar")).toBeInTheDocument();
    expect(screen.queryByTestId("why-behaviour-block")).toBeNull();
  });

  it.each([
    ["a negative count", { ...FLIPS, worse: -1 }],
    ["a count as text", { ...FLIPS, worse: "61" }],
    ["a fraction", { ...FLIPS, better: 1.5 }],
    ["a missing count", { worse: 61, better: 4 }],
    ["no pairs at all", { worse: 0, better: 0, same: 0 }],
  ])("draws no flip bar for %s", (_l, flips) => {
    state.query = withResult({ behaviour: behaviour(), flips });
    renderPage();
    expect(screen.queryByTestId("why-flip-bar")).toBeNull();
  });

  it("shows the saved example pair side by side, the differing turn marked", () => {
    state.query = withResult({
      behaviour: behaviour(),
      example_pair: EXAMPLE_PAIR,
    });
    renderPage();
    const pair = screen.getByTestId("why-example-pair");
    expect(
      within(pair).getByRole("heading", { level: 4, name: "One example" }),
    ).toBeInTheDocument();
    const after = within(pair).getByTestId("why-example-after");
    expect(within(after).getByText("After")).toBeInTheDocument();
    const turn = within(after)
      .getByText("Done, I've refunded you.")
      .closest("[data-differs]");
    expect(turn).toHaveAttribute("data-differs", "true");
    expect(within(turn).getByText("Agent")).toBeInTheDocument();
    // The pair went worse, so the after side's differing turn is the failing
    // one. Not by colour alone: a bar on its left, and words a screen reader
    // says.
    expect(turn).toHaveAttribute("data-fails", "true");
    expect(turn).toHaveTextContent("This turn differs. This run failed.");
    expect(turn).toHaveStyle({
      borderLeftStyle: "solid",
      borderLeftColor: theme.palette.status.danger.solid,
    });
    const same = within(after)
      .getByText("Where is my refund?")
      .closest("[data-differs]");
    expect(same).not.toHaveTextContent("This turn differs.");
    expect(same).toHaveAttribute("data-fails", "false");
    expect(same).not.toHaveStyle({
      borderLeftColor: theme.palette.status.danger.solid,
    });
    // The before side's differing turn keeps the neutral bar.
    const before = within(pair).getByTestId("why-example-before");
    expect(before).toHaveTextContent("It is pending and settles in 2 days.");
    const beforeTurn = within(before)
      .getByText("It is pending and settles in 2 days.")
      .closest("[data-differs]");
    expect(beforeTurn).toHaveAttribute("data-fails", "false");
    expect(beforeTurn).not.toHaveTextContent("This run failed.");
    expect(beforeTurn).toHaveStyle({
      borderLeftColor: theme.palette.text.primary,
    });
    // The side's label is cut to one line; its tooltip, which the keyboard
    // reaches, holds all of it.
    const label = within(after).getByText("Prompt v2.4 · not resolved");
    expect(label).toHaveAttribute("tabindex", "0");
  });

  it("writes a turn's text as text, never as markup", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    state.query = withResult({
      behaviour: behaviour(),
      example_pair: {
        ...EXAMPLE_PAIR,
        after: { turns: [{ role: "assistant", text: hostile }] },
      },
    });
    renderPage();
    const pair = screen.getByTestId("why-example-pair");
    expect(within(pair).getByText(hostile)).toBeInTheDocument();
    expect(pair.querySelector("img")).toBeNull();
  });

  it.each([
    ["one side missing", { before: EXAMPLE_PAIR.before }],
    [
      "a side with no text",
      { ...EXAMPLE_PAIR, after: { turns: [{ role: "user", text: " " }] } },
    ],
    ["turns that are not a list", { before: { turns: "hi" }, after: {} }],
  ])("draws no example for %s", (_l, examplePair) => {
    state.query = withResult({
      behaviour: behaviour(),
      example_pair: examplePair,
    });
    renderPage();
    expect(screen.queryByTestId("why-example-pair")).toBeNull();
  });

  it.each([
    ["two changes at once", "agent"],
    ["two changes at once led by an eval", "measurement"],
  ])("draws neither for %s", (_l, family) => {
    const base = explanation().result;
    state.query = withResult({
      verdict: { ...base.verdict, kind: "overlap" },
      family,
      behaviour: behaviour(),
      flips: FLIPS,
      example_pair: EXAMPLE_PAIR,
    });
    renderPage();
    expect(section()).toBeInTheDocument();
    expect(screen.queryByTestId("why-flip-bar")).toBeNull();
    expect(screen.queryByTestId("why-example-pair")).toBeNull();
  });

  it("draws neither for a single cause that is a new mix of requests", () => {
    state.query = withResult({
      family: "users",
      behaviour: behaviour(),
      flips: FLIPS,
      example_pair: EXAMPLE_PAIR,
    });
    renderPage();
    fireEvent.click(
      within(section()).getByRole("button", {
        name: "Show How new requests differ",
      }),
    );
    expect(rows()).toHaveLength(3);
    expect(screen.queryByTestId("why-flip-bar")).toBeNull();
    expect(screen.queryByTestId("why-example-pair")).toBeNull();
  });
});

describe("Matched pairs the behaviour stage saved", () => {
  const original = Element.prototype.scrollIntoView;
  let scrolled;

  // The explanation with the given matched-pairs fields in the behaviour
  // summary, where the stage keeps them.
  const stageResult = (summary, rest = {}) =>
    withResult({ behaviour: behaviour({ summary }), ...rest });

  // Stands in for the prompt diff another part of the page draws.
  function addDiff(parent = document.body) {
    const diff = document.createElement("div");
    diff.setAttribute("data-testid", "why-prompt-diff");
    [
      ["same", "Be brief."],
      ["del", "Offer to move bookings."],
      ["add", "Never move bookings."],
    ].forEach(([op, text]) => {
      const line = document.createElement("div");
      line.setAttribute("data-op", op);
      line.textContent = text;
      diff.appendChild(line);
    });
    parent.appendChild(diff);
    return diff;
  }

  // Stands in for the part of the page that shows one change.
  function addChangePart(eventId) {
    const part = document.createElement("div");
    part.setAttribute("data-event", eventId);
    part.setAttribute("data-testid", "stand-in-change");
    document.body.appendChild(part);
    return part;
  }

  beforeEach(() => {
    scrolled = [];
    Element.prototype.scrollIntoView = vi.fn(function scroll() {
      scrolled.push(this);
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    if (original === undefined) delete Element.prototype.scrollIntoView;
    else Element.prototype.scrollIntoView = original;
    document
      .querySelectorAll(
        '[data-testid="why-prompt-diff"], [data-testid="stand-in-change"]',
      )
      .forEach((node) => node.remove());
  });

  it("draws the flip bar from the summary's counts, with what was matched", async () => {
    state.query = stageResult({ flips: STAGE_FLIPS });
    renderPage();
    const bar = screen.getByTestId("why-flip-bar");
    expect(within(bar).getByText("200 matched pairs")).toBeInTheDocument();
    expect(
      within(bar).getByRole("img", {
        name: "31 worse, 4 better, 165 unchanged",
      }),
    ).toBeInTheDocument();
    fireEvent.mouseOver(
      within(bar).getByRole("button", {
        name: "What the pairs were matched on",
      }),
    );
    expect(await tooltip()).toHaveTextContent(
      "Matched on same day, service, entry span and first tool.",
    );
  });

  it("shows the summary's example pair, the failing turn in the failure colour", () => {
    state.query = stageResult({
      flips: STAGE_FLIPS,
      example_pair: STAGE_EXAMPLE_PAIR,
    });
    renderPage();
    const pair = screen.getByTestId("why-example-pair");
    expect(within(pair).getByText("Prompt v2.4 · error")).toBeInTheDocument();
    const failing = within(pair)
      .getByText("Sorry, I can't change bookings.")
      .closest("[data-differs]");
    expect(failing).toHaveAttribute("data-fails", "true");
    expect(failing).toHaveStyle({
      borderLeftColor: theme.palette.status.danger.solid,
    });
    const before = within(pair)
      .getByText("Yes, it is moved to Friday.")
      .closest("[data-differs]");
    expect(before).toHaveAttribute("data-fails", "false");
    expect(before).toHaveStyle({
      borderLeftColor: theme.palette.text.primary,
    });
  });

  it("opens each side's trace", () => {
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    renderPage();
    const pair = screen.getByTestId("why-example-pair");
    expect(
      within(pair).getByRole("link", { name: "Open the before trace" }),
    ).toHaveAttribute("href", `/dashboard/observe/p1/trace/${BEFORE_TRACE}`);
    const open = within(pair).getByRole("link", {
      name: "Open the after trace",
    });
    expect(open).toHaveTextContent(/^Open$/);
    fireEvent.click(open);
    expect(screen.getByTestId("trace-page")).toHaveTextContent(
      `p1 ${AFTER_TRACE}`,
    );
    expect(screen.queryByTestId("why-example-pair")).toBeNull();
  });

  it("offers no Open for a pair saved without trace ids", () => {
    state.query = withResult({
      behaviour: behaviour(),
      example_pair: EXAMPLE_PAIR,
    });
    renderPage();
    const pair = screen.getByTestId("why-example-pair");
    expect(within(pair).queryByRole("link")).toBeNull();
    expect(within(pair).queryByText("Open")).toBeNull();
  });

  it("keeps a new eval's example neutral, with no changed-line link", () => {
    addDiff();
    state.query = stageResult(
      { example_pair: STAGE_EXAMPLE_PAIR },
      { family: "measurement" },
    );
    renderPage();
    const turn = screen
      .getByText("Sorry, I can't change bookings.")
      .closest("[data-differs]");
    expect(turn).toHaveAttribute("data-fails", "false");
    expect(turn).toHaveTextContent("This turn differs.");
    expect(turn).not.toHaveTextContent("This run failed.");
    expect(turn).toHaveStyle({ borderLeftColor: theme.palette.text.primary });
    expect(screen.queryByRole("button", { name: "Changed line" })).toBeNull();
  });

  it("draws neither when the stage saved no pairs", () => {
    state.query = stageResult({
      flips: null,
      example_pair: null,
      pairs_reason: "too_few_pairs",
    });
    renderPage();
    expect(section()).toBeInTheDocument();
    expect(screen.queryByTestId("why-flip-bar")).toBeNull();
    expect(screen.queryByTestId("why-example-pair")).toBeNull();
  });

  it("has no changed-line link when the page shows no prompt diff", () => {
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    renderPage();
    expect(screen.getByTestId("why-example-pair")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Changed line" })).toBeNull();
  });

  it("scrolls to and flashes the changed line from the failing turn", () => {
    const diff = addDiff();
    const line = diff.querySelector('[data-op="add"]');
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    const view = renderPage();
    const links = screen.getAllByRole("button", { name: "Changed line" });
    // Only the failing turn links to it.
    expect(links).toHaveLength(1);
    expect(links[0].closest("[data-differs]")).toHaveAttribute(
      "data-fails",
      "true",
    );
    fireEvent.click(links[0]);
    expect(scrolled).toHaveLength(1);
    expect(scrolled[0]).toBe(line);
    expect(line).toHaveAttribute("data-flash", "true");
    expect(line).toHaveFocus();
    expect(line.style.outline).toContain("solid");
    // The line is left as it was once the page goes; the tab stop added for
    // the focus goes when focus leaves the line.
    view.unmount();
    expect(line).not.toHaveAttribute("data-flash");
    expect(line.style.outline).toBe("");
    expect(line).toHaveFocus();
    line.blur();
    expect(line).not.toHaveAttribute("tabindex");
  });

  it("puts the changed line back when the flash ends, keeping focus on it", () => {
    const line = addDiff().querySelector('[data-op="add"]');
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    renderPage();
    const link = screen.getByRole("button", { name: "Changed line" });
    vi.useFakeTimers();
    fireEvent.click(link);
    expect(line).toHaveAttribute("data-flash", "true");
    // The flash lasts 1.3 s.
    vi.advanceTimersByTime(1300);
    expect(line).not.toHaveAttribute("data-flash");
    expect(line.style.outline).toBe("");
    expect(line).toHaveFocus();
    expect(line).toHaveAttribute("tabindex", "-1");
    line.blur();
    expect(line).not.toHaveAttribute("tabindex");
  });

  it("links to the leading change's own diff where the page marks it", () => {
    addDiff(addChangePart("another-change"));
    const part = addChangePart(PROMPT_EVENT);
    addDiff(part);
    const own = part.querySelector('[data-op="add"]');
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Changed line" }));
    expect(scrolled).toHaveLength(1);
    expect(scrolled[0]).toBe(own);
  });

  it("has no changed-line link when only another change's diff shows", () => {
    addChangePart(PROMPT_EVENT);
    addDiff(addChangePart("another-change"));
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    renderPage();
    expect(screen.getByTestId("why-example-pair")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Changed line" })).toBeNull();
  });

  it("shows the changed-line link once the diff appears on the page", async () => {
    state.query = stageResult({ example_pair: STAGE_EXAMPLE_PAIR });
    renderPage();
    expect(screen.queryByRole("button", { name: "Changed line" })).toBeNull();
    await act(async () => {
      addDiff();
    });
    expect(
      await screen.findByRole("button", { name: "Changed line" }),
    ).toBeInTheDocument();
  });

  it("keeps the flip bar and the example's labels within 35 words", () => {
    addDiff();
    state.query = stageResult({
      flips: STAGE_FLIPS,
      example_pair: STAGE_EXAMPLE_PAIR,
    });
    renderPage();
    expect(
      screen.getByRole("button", { name: "Changed line" }),
    ).toBeInTheDocument();
    // A transcript is exempt from the cap: each turn's role, text and the
    // words a screen reader says are left out; Changed line is counted.
    const pair = screen.getByTestId("why-example-pair").cloneNode(true);
    pair
      .querySelectorAll(
        '[data-testid="why-example-turn"] > p, [data-testid="why-example-turn"] > span',
      )
      .forEach((node) => node.remove());
    expect(pair.textContent).toContain("Changed line");
    const words = wordsIn(screen.getByTestId("why-flip-bar")) + wordsIn(pair);
    expect(words).toBeGreaterThan(0);
    expect(words).toBeLessThanOrEqual(35);
  });
});
