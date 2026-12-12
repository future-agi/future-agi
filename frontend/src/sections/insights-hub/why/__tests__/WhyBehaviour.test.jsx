import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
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

import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords } from "../whyApi";
import WhyPage from "../WhyPage";
import { PROMPT_EVENT, explanation } from "./whyFixtures";
import {
  EXAMPLE_PAIR,
  FLIPS,
  LONG_PATH,
  PATH,
  ROWS,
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

const renderPage = () =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[URL]}>
        <Routes>
          <Route
            path="/dashboard/insights/:observeId/reports/why/:explanationId"
            element={<WhyPage />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

const section = () => screen.getByTestId("why-behaviour");
const rowList = () =>
  screen.getByRole("list", { name: "Measures, without and with the change" });
const rows = () => within(rowList()).getAllByRole("listitem");
const pathList = (side) =>
  screen.getByRole("list", { name: `${side}, most common path` });

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  state.query = withResult({ behaviour: behaviour() });
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("The behaviour rows", () => {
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
    // The unit is in the tooltip, not in the row.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "reminder.create, calls per run · Other versions 0.92 · Prompt v2.4 0.04",
    );
    expect(rows()[0]).not.toHaveTextContent("per run");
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

  it("colours no row when no measure changed", () => {
    state.query = withResult({
      behaviour: behaviour({
        summary: {
          rows: ROWS.map((row, i) => ({ ...row, change: i ? null : 0 })),
        },
      }),
    });
    renderPage();
    expect(rows().some((row) => row.dataset.hot === "true")).toBe(false);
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
    expect(await screen.findByRole("tooltip")).toHaveTextContent(label);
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
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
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
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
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
  ])(
    "says in a few words why it has nothing to compare (%#)",
    (part, text) => {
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
    },
  );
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
    expect(screen.getByTestId("why-flip-same")).toHaveTextContent(
      "135 unchanged",
    );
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
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Matched on same kind of request, same tool reply.",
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
      expect(screen.getByTestId("why-flip-same")).toHaveTextContent(
        "135 unchanged",
      );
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
    // Not by colour alone: a bar on its left, and words a screen reader says.
    expect(turn).toHaveTextContent("This turn differs.");
    expect(turn).toHaveStyle({
      borderLeftStyle: "solid",
      borderLeftColor: theme.palette.text.primary,
    });
    const same = within(after)
      .getByText("Where is my refund?")
      .closest("[data-differs]");
    expect(same).not.toHaveTextContent("This turn differs.");
    expect(same).not.toHaveStyle({
      borderLeftColor: theme.palette.text.primary,
    });
    expect(
      within(pair).getByTestId("why-example-before"),
    ).toHaveTextContent("It is pending and settles in 2 days.");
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
