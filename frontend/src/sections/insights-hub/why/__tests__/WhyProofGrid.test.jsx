import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ query: null }));

vi.mock("react-apexcharts", () => ({ default: () => null }));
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
import {
  causeRows,
  comparisonFor,
  countWords,
  gridTones,
  interactionGridOf,
  modelTableOf,
  ruledOutRows,
} from "../whyApi";
import InteractionGrid from "../InteractionGrid";
import ModelTable from "../ModelTable";
import WhyPage from "../WhyPage";
import {
  ALSO_MOVED,
  EARLIER_VERSION,
  MODEL_EVENT,
  MODEL_GRID,
  MODEL_SIDES,
  PROMPT_CAUSE_SOURCES,
  PROMPT_EVENT,
  breakdownExplanation,
  explanation,
} from "./whyFixtures";

const light = createTheme({ palette: palette("light") });
const dark = createTheme({ palette: palette("dark") });
const URL = "/dashboard/insights/p1/reports/why/e1";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

// The page's own reads (releases, splits) need a query client; the
// explanation itself comes from `state.query`.
const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

const renderPage = () =>
  render(
    <QueryClientProvider client={newClient()}>
      <ThemeProvider theme={light}>
        <MemoryRouter initialEntries={[URL]}>
          <Routes>
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<WhyPage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

const renderIn = (theme, node) =>
  render(<ThemeProvider theme={theme}>{node}</ThemeProvider>);

// Words in an element as the budget counts them, text node by text node.
function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

// The saved explanation with the model change's comparison extended.
const withModel = (extra, result = {}) => {
  const { comparisons } = explanation().result;
  return breakdownExplanation({
    result: {
      comparisons: {
        ...comparisons,
        [MODEL_EVENT]: { ...comparisons[MODEL_EVENT], ...extra },
      },
      ...result,
    },
  });
};

// The model change measured as the cause, with the prompt change ruled out.
const modelCause = (extra) =>
  withModel(extra, {
    cause_event_id: MODEL_EVENT,
    waterfall: [
      { kind: "anchor", label: "Before", value: 92 },
      {
        kind: "step",
        label: "claude-haiku-5-5",
        d: -30,
        event_id: MODEL_EVENT,
        source: "model",
      },
      { kind: "rest", label: "Not explained", d: -1, leads: null },
      { kind: "anchor", label: "After", value: 61 },
    ],
    sources: PROMPT_CAUSE_SOURCES.map((s) => {
      if (s.source === "model") return { ...s, state: "cause" };
      if (s.source === "prompt") return { ...s, state: "not_it" };
      return s;
    }),
  });

const openModelProof = () =>
  fireEvent.click(
    screen.getByRole("button", { name: "claude-haiku-5-5, Not it" }),
  );
const openModelChip = () =>
  fireEvent.click(
    screen.getByRole("button", { name: "Model & provider, Not it" }),
  );
const openModelCause = () =>
  fireEvent.click(
    screen.getByRole("button", {
      name: "claude-haiku-5-5, Nov 26, 09:00 UTC",
    }),
  );

const tones = (grid) =>
  within(grid)
    .getAllByTestId("why-grid-row")
    .map((row) =>
      within(row)
        .getAllByTestId("why-grid-cell")
        .map((cell) => cell.dataset.tone),
    );

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  state.query = loaded(breakdownExplanation());
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("The grid by prompt version and model", () => {
  it("shows both groups by prompt version in a ruled-out model's proof", () => {
    state.query = loaded(withModel({ interaction_grid: MODEL_GRID }));
    renderPage();
    openModelProof();
    const proof = screen.getByTestId("why-proof");
    const grid = within(proof).getByTestId("why-grid");
    const table = within(grid).getByRole("table", {
      name: "By prompt version and model",
    });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((head) => head.textContent),
    ).toEqual(["Prompt", "claude-haiku-5-5", "Other models"]);
    const rows = within(table).getAllByTestId("why-grid-row");
    // A version a change of the run names reads by that name; another by a
    // short id.
    expect(
      rows.map((row) => within(row).getByRole("rowheader").textContent),
    ).toEqual(["Version 9a8b7c6d", "Prompt v2.4"]);
    expect(
      rows.map((row) =>
        within(row)
          .getAllByTestId("why-grid-cell")
          .map((cell) => cell.textContent),
      ),
    ).toEqual([
      ["90%", "91%"],
      ["–", "55%"],
    ]);
  });

  it("mutes a cell with too few traces and tints the worse one", () => {
    state.query = loaded(withModel({ interaction_grid: MODEL_GRID }));
    renderPage();
    openModelProof();
    const grid = screen.getByTestId("why-grid");
    expect(tones(grid)).toEqual([
      ["plain", "plain"],
      ["empty", "worse"],
    ]);
    const empty = within(grid)
      .getAllByTestId("why-grid-cell")
      .find((cell) => cell.dataset.tone === "empty");
    expect(empty).toHaveAttribute("aria-label", "Too few traces");
    expect(empty).not.toHaveAttribute("tabindex");
  });

  it("keeps each cell's traces and range in its tooltip", async () => {
    state.query = loaded(withModel({ interaction_grid: MODEL_GRID }));
    renderPage();
    openModelProof();
    const worse = within(screen.getByTestId("why-grid"))
      .getAllByTestId("why-grid-cell")
      .find((cell) => cell.dataset.tone === "worse");
    // Worse says so without its colour, to a screen reader too.
    expect(within(worse).getByRole("img", { name: "Worse" })).toBeVisible();
    expect(worse).toHaveAttribute("tabindex", "0");
    fireEvent.mouseOver(worse);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "900 traces · ±1.6 points",
    );
  });

  it("shows the grid beside the bars in the model chip's popover", () => {
    state.query = loaded(withModel({ interaction_grid: MODEL_GRID }));
    renderPage();
    openModelChip();
    const popover = screen.getByTestId("why-chip-popover");
    // The bars keep the two groups' own values, which no cell of the grid has.
    expect(within(popover).getByText("60%")).toBeInTheDocument();
    expect(within(popover).getByText("61%")).toBeInTheDocument();
    const grid = within(popover).getByTestId("why-grid");
    expect(tones(grid)).toEqual([
      ["plain", "plain"],
      ["empty", "worse"],
    ]);
  });

  it("shows the grid for a comparison that settled nothing, as it can say why", () => {
    state.query = loaded(
      withModel(
        { interaction_grid: MODEL_GRID },
        {
          sources: PROMPT_CAUSE_SOURCES.map((s) =>
            s.source === "model"
              ? {
                  ...s,
                  state: "not_tested",
                  word: "claude-haiku-5-5, Nov 26, not checked",
                }
              : s,
          ),
        },
      ),
    );
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: "Model & provider, Not checked" }),
    );
    const popover = screen.getByTestId("why-chip-popover");
    expect(within(popover).getByTestId("why-grid")).toBeInTheDocument();
    expect(within(popover).getByTestId("why-check-it")).toBeInTheDocument();
  });

  it("says the grid holds up to the two most common groups, the rest in the overall comparison", async () => {
    state.query = loaded(withModel({ interaction_grid: MODEL_GRID }));
    renderPage();
    openModelProof();
    fireEvent.mouseOver(screen.getByText("By prompt version and model"));
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("up to the two most common");
    expect(tip).toHaveTextContent("in the overall comparison only");
  });

  it("writes long names whole, so names sharing a start read apart without a pointer", () => {
    const head = "openai/gpt-5.1-mini-2026-11-24-support-agent-";
    const { result } = withModel({
      interaction_grid: {
        by: "prompt",
        columns: [
          {
            level: EARLIER_VERSION,
            with: { value: 90, n: 60, ci: 4.1 },
            without: { value: 91, n: 250, ci: 2.3 },
          },
        ],
      },
    });
    const grid = {
      ...interactionGridOf(result, MODEL_EVENT),
      withName: `${head}refunds`,
      withoutName: `${head}returns`,
    };
    renderIn(light, <InteractionGrid grid={grid} unit="%" lowerWorse />);
    const names = screen.getAllByTestId("why-proof-name");
    expect(names.map((name) => name.textContent)).toEqual([
      `${head}refunds`,
      `${head}returns`,
      "Version 9a8b7c6d",
    ]);
    for (const name of names) {
      // Nothing cut it short or hides the end behind a hover.
      expect(name).not.toHaveStyle({ textOverflow: "ellipsis" });
      expect(name).not.toHaveStyle({ whiteSpace: "nowrap" });
      expect(name.closest("[title]")).toBeNull();
    }
  });

  it("shows no grid where the run kept none", () => {
    renderPage();
    openModelProof();
    expect(screen.getByTestId("why-proof")).toBeInTheDocument();
    expect(screen.queryByTestId("why-grid")).toBeNull();
  });

  it("shows no grid when none of its cells has a value", () => {
    const empty = {
      by: "prompt",
      columns: MODEL_GRID.columns.map((column) => ({
        ...column,
        with: null,
        without: null,
      })),
    };
    state.query = loaded(withModel({ interaction_grid: empty }));
    renderPage();
    openModelProof();
    expect(screen.queryByTestId("why-grid")).toBeNull();
  });

  it.each([
    ["no grid", undefined],
    ["a null grid", null],
    ["a grid by another lane", { ...MODEL_GRID, by: "day" }],
    ["a grid with no columns", { by: "prompt", columns: [] }],
  ])("reads %s as none", (_label, grid) => {
    const { result } = withModel({ interaction_grid: grid });
    expect(interactionGridOf(result, MODEL_EVENT)).toBeNull();
  });

  it("names the rows by model for a prompt change, and a level not recorded", () => {
    const { result } = breakdownExplanation();
    const grid = interactionGridOf(
      {
        ...result,
        comparisons: {
          [PROMPT_EVENT]: {
            ...result.comparisons[PROMPT_EVENT],
            interaction_grid: {
              by: "model",
              columns: [
                {
                  level: "openai/gpt-5.1-mini",
                  with: { value: 55, n: 900, ci: 1.6 },
                  without: { value: 91, n: 200, ci: 2.1 },
                },
                {
                  level: "(not set)",
                  with: { value: 54, n: 40, ci: 5 },
                  without: null,
                },
              ],
            },
          },
        },
      },
      PROMPT_EVENT,
    );
    expect(grid).toMatchObject({
      by: "model",
      withName: "Prompt v2.4",
      withoutName: "Other versions",
    });
    expect(grid.rows.map((row) => row.name)).toEqual([
      "openai/gpt-5.1-mini",
      // The spans did not record a model: not a claim that none ran.
      "Model not recorded",
    ]);
  });

  it("names a prompt version the spans did not record as not recorded", () => {
    const { result } = withModel({
      interaction_grid: {
        by: "prompt",
        columns: [{ level: "(not set)", with: { value: 70, n: 30 } }],
      },
    });
    expect(
      interactionGridOf(result, MODEL_EVENT).rows.map((row) => row.name),
    ).toEqual(["Prompt not recorded"]);
  });

  it("joins a set of versions by name", () => {
    const { result } = withModel({
      interaction_grid: {
        by: "prompt",
        columns: [
          {
            level: `${EARLIER_VERSION}, 3f1c9a52-0000-4000-8000-000000000024`,
            with: { value: 70, n: 30 },
            without: null,
          },
        ],
      },
    });
    const grid = interactionGridOf(result, MODEL_EVENT);
    expect(grid.rows.map((row) => row.name)).toEqual([
      "Version 9a8b7c6d + Prompt v2.4",
    ]);
  });

  it("names a version by its change, not by a label moved onto it", () => {
    const { result } = withModel({ interaction_grid: MODEL_GRID });
    const move = (id, at, label) => ({
      id,
      kind: "prompt",
      at,
      label,
      ref: "3f1c9a52-0000-4000-8000-000000000024",
    });
    const grid = interactionGridOf(
      {
        ...result,
        events: [
          move(
            "prompt:label-6:20261124T2100",
            "2026-11-24T21:00:00+00:00",
            "production → v2.4",
          ),
          ...result.events,
          move(
            "prompt:label-7:20261125T0900",
            "2026-11-25T09:00:00+00:00",
            "production removed from v2.4",
          ),
        ],
      },
      MODEL_EVENT,
    );
    expect(grid.rows.map((row) => row.name)).toEqual([
      "Version 9a8b7c6d",
      "Prompt v2.4",
    ]);
  });

  it("keeps the grid off a change that came after", () => {
    const { result } = withModel({ interaction_grid: MODEL_GRID });
    expect(interactionGridOf(result, MODEL_EVENT)).not.toBeNull();
    const [row] = ruledOutRows({
      ...result,
      sources: [{ ...PROMPT_CAUSE_SOURCES[1], state: "after" }],
    });
    expect(row).toMatchObject({
      state: "after",
      eventId: MODEL_EVENT,
      grid: null,
    });
  });

  it("marks no cell when the cells read alike or the measure has no worse side", () => {
    const row = (a, b) => ({ key: `${a}`, name: "x", cells: [a, b] });
    const cell = (value) => ({ value, n: 50, ci: 2 });
    const close = [row(cell(90), cell(91)), row(cell(89), null)];
    expect(gridTones(close, "%", true)).toEqual([
      ["plain", "plain"],
      ["plain", "empty"],
    ]);
    const apart = [row(cell(90), cell(91)), row(cell(55), cell(56))];
    expect(gridTones(apart, "%", null)).toEqual([
      ["plain", "plain"],
      ["plain", "plain"],
    ]);
    // A higher value is worse for a latency: the high cells are marked.
    const latency = [row(cell(900), cell(910)), row(cell(2400), cell(2300))];
    expect(gridTones(latency, "ms", false)).toEqual([
      ["plain", "plain"],
      ["worse", "worse"],
    ]);
  });

  it.each([
    ["light", light],
    ["dark", dark],
  ])("draws the cells in the %s mode's colours", (_mode, theme) => {
    const { result } = withModel({ interaction_grid: MODEL_GRID });
    renderIn(
      theme,
      <InteractionGrid
        grid={interactionGridOf(result, MODEL_EVENT)}
        unit="%"
        lowerWorse
      />,
    );
    const cells = screen.getAllByTestId("why-grid-cell");
    const byTone = (tone) => cells.find((cell) => cell.dataset.tone === tone);
    expect(byTone("worse")).toHaveStyle({
      backgroundColor: theme.palette.status.danger.bg,
      color: theme.palette.status.danger.fg,
    });
    expect(byTone("plain")).toHaveStyle({
      backgroundColor: theme.palette.action.hover,
    });
    expect(byTone("empty")).toHaveStyle({ color: theme.palette.text.disabled });
  });
});

describe("The two models on the same days", () => {
  it("lists each measure for both models in the model cause's row", () => {
    state.query = loaded(
      modelCause({ also_moved: ALSO_MOVED, sides: MODEL_SIDES }),
    );
    renderPage();
    expect(screen.queryByTestId("why-model-table")).toBeNull();
    openModelCause();
    const body = screen.getByTestId("why-cause-body");
    const table = within(body).getByTestId("why-model-table");
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((head) => head.textContent),
    ).toEqual(["", "openai/gpt-5.1-mini", "claude-haiku-5-5"]);
    expect(
      within(table)
        .getAllByTestId("why-model-row")
        .map((row) => [...row.children].map((cell) => cell.textContent)),
    ).toEqual([
      ["Task completion", "61%", "60%"],
      ["Error rate", "1.2%", "4.3%"],
      ["Cost per trace", "$0.042", "$0.042"],
    ]);
    // The table holds the measures, so the chips do not repeat them.
    expect(within(body).queryByTestId("why-also-moved")).toBeNull();
  });

  it("names a side for its model only when every trace of it ran on that one", () => {
    // 996 of 1,000 traces without the change ran gpt-5.1-mini, 4 another.
    const { result } = modelCause({
      also_moved: ALSO_MOVED,
      sides: {
        ...MODEL_SIDES,
        without_dist: {
          "openai/gpt-5.1-mini": 0.996,
          "openai/gpt-4o": 0.004,
        },
      },
    });
    const table = modelTableOf(result, MODEL_EVENT, "task completion");
    expect(table).toMatchObject({
      withName: "claude-haiku-5-5",
      withoutName: "Without claude-haiku-5-5",
    });
    // The number explained reads with a capital, as the other rows do.
    expect(table.rows[0]).toEqual({
      key: "explained",
      label: "Task completion",
      withText: "60%",
      withoutText: "61%",
    });
  });

  it("names the side with the change as a group when its traces also ran another model", () => {
    // One trace in five with the change also ran the earlier model.
    const { result } = modelCause({
      also_moved: ALSO_MOVED,
      sides: {
        ...MODEL_SIDES,
        with_dist: {
          "anthropic/claude-haiku-5-5": 0.8,
          "openai/gpt-5.1-mini": 0.2,
        },
      },
    });
    expect(modelTableOf(result, MODEL_EVENT, "task completion")).toMatchObject({
      withName: "With claude-haiku-5-5",
      withoutName: "openai/gpt-5.1-mini",
    });
    // Traces whose model was not recorded are no model to name either.
    const unrecorded = modelCause({
      also_moved: ALSO_MOVED,
      sides: { ...MODEL_SIDES, without_dist: { "(not set)": 1 } },
    }).result;
    expect(
      modelTableOf(unrecorded, MODEL_EVENT, "task completion").withoutName,
    ).toBe("Without claude-haiku-5-5");
  });

  it("writes a dash for a side a measure is missing", () => {
    const latency = {
      metric: "mean_latency",
      label: "Mean latency",
      with: 900,
      without: null,
      unit: "ms",
    };
    const { result } = modelCause({ also_moved: [latency] });
    const table = modelTableOf(result, MODEL_EVENT, "Task completion");
    expect(table.rows[1]).toMatchObject({
      label: "Mean latency",
      withText: "900 ms",
      withoutText: "–",
    });
  });

  it("keeps the number explained with a dash when one of its sides is missing", () => {
    const { comparisons } = explanation().result;
    const { result } = modelCause({
      also_moved: ALSO_MOVED,
      without: { ...comparisons[MODEL_EVENT].without, value: null },
    });
    const table = modelTableOf(result, MODEL_EVENT, "Task completion");
    expect(table.rows[0]).toEqual({
      key: "explained",
      label: "Task completion",
      withText: "60%",
      withoutText: "–",
    });
  });

  it("keeps a measure the run could not take on either side, as two dashes", () => {
    // No root span in either group: the latency came back with no value.
    const unmeasured = {
      metric: "mean_latency",
      label: "Mean latency",
      with: null,
      without: null,
      unit: "ms",
    };
    const table = modelTableOf(
      modelCause({ also_moved: [...ALSO_MOVED, unmeasured] }).result,
      MODEL_EVENT,
      "Task completion",
    );
    expect(table.rows.map((row) => row.label)).toEqual([
      "Task completion",
      "Error rate",
      "Cost per trace",
      "Mean latency",
    ]);
    expect(table.rows[3]).toMatchObject({ withText: "–", withoutText: "–" });
    // A measure the run did not return is not a row.
    const without = modelTableOf(
      modelCause({ also_moved: ALSO_MOVED }).result,
      MODEL_EVENT,
      "Task completion",
    );
    expect(without.rows.map((row) => row.label)).not.toContain("Mean latency");
  });

  it("writes two costs that differ so they read apart, however small", () => {
    const cost = {
      metric: "cost_per_trace",
      label: "Cost per trace",
      with: 0.0004,
      without: 0.0001,
      unit: "USD",
    };
    const table = modelTableOf(
      modelCause({ also_moved: [cost] }).result,
      MODEL_EVENT,
      "Task completion",
    );
    expect(table.rows[1]).toMatchObject({
      withText: "$0.0004",
      withoutText: "$0.0001",
    });
    // A side missing is still a dash, and the side alone is not "$0".
    const half = modelTableOf(
      modelCause({ also_moved: [{ ...cost, without: null }] }).result,
      MODEL_EVENT,
      "Task completion",
    );
    expect(half.rows[1]).toMatchObject({
      withText: "$0.0004",
      withoutText: "–",
    });
  });

  it("has no table to open when the run kept no other measure", () => {
    state.query = loaded(modelCause({ sides: MODEL_SIDES }));
    renderPage();
    const row = screen.getByTestId("why-cause-row");
    expect(within(row).queryByRole("button")).toBeNull();
    expect(screen.queryByTestId("why-model-table")).toBeNull();
  });

  it("keeps the table to a model change", () => {
    const { result } = breakdownExplanation();
    const prompt = {
      ...result,
      comparisons: {
        ...result.comparisons,
        [PROMPT_EVENT]: {
          ...result.comparisons[PROMPT_EVENT],
          also_moved: ALSO_MOVED,
        },
      },
    };
    expect(modelTableOf(prompt, PROMPT_EVENT, "Task completion")).toBeNull();
    const [row] = causeRows(prompt);
    expect(row.modelTable).toBeNull();
  });

  it.each([
    ["light", light],
    ["dark", dark],
  ])("draws the table in the %s mode", (_mode, theme) => {
    const { result } = modelCause({
      also_moved: ALSO_MOVED,
      sides: MODEL_SIDES,
    });
    const table = modelTableOf(result, MODEL_EVENT, "Task completion");
    renderIn(theme, <ModelTable table={table} />);
    const shown = screen.getByTestId("why-model-table");
    expect(within(shown).getAllByTestId("why-model-row")).toHaveLength(3);
    expect(within(shown).getByText("Models on the same days")).toHaveStyle({
      color: theme.palette.text.tertiary,
    });
    expect(within(shown).getAllByRole("cell")[0]).toHaveStyle({
      color: theme.palette.text.primary,
    });
  });
});

describe("The balance check", () => {
  const unbalanced = {
    effect: -1,
    reweighted_effect: -0.4,
    balance: { dimension: [], balanced: false },
  };

  it("notes an unbalanced comparison and its reweighted gap in the popover", () => {
    state.query = loaded(withModel(unbalanced));
    renderPage();
    openModelChip();
    const popover = screen.getByTestId("why-chip-popover");
    expect(within(popover).getByTestId("why-unbalanced")).toHaveTextContent(
      /^Unbalanced$/,
    );
    expect(within(popover).getByTestId("why-reweighted")).toHaveTextContent(
      /^Gap −1 · −0\.4 reweighted$/,
    );
  });

  it("notes it in a ruled-out change's proof too", () => {
    state.query = loaded(withModel(unbalanced));
    renderPage();
    openModelProof();
    const proof = screen.getByTestId("why-proof");
    expect(within(proof).getByTestId("why-unbalanced")).toBeInTheDocument();
    expect(within(proof).getByTestId("why-reweighted")).toHaveTextContent(
      "Gap −1 · −0.4 reweighted",
    );
  });

  it("says which gap the ranges describe in the tooltip", async () => {
    state.query = loaded(withModel(unbalanced));
    renderPage();
    openModelProof();
    fireEvent.mouseOver(screen.getByTestId("why-reweighted"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The ranges and odds are for this gap.",
    );
  });

  it("shows the reweighted gap without the note for alike groups", () => {
    state.query = loaded(
      withModel({
        ...unbalanced,
        balance: { dimension: [], balanced: true },
      }),
    );
    renderPage();
    openModelProof();
    const proof = screen.getByTestId("why-proof");
    expect(within(proof).queryByTestId("why-unbalanced")).toBeNull();
    expect(within(proof).getByTestId("why-reweighted")).toBeInTheDocument();
  });

  // A rollout where the groups' plain averages sit 32 points apart, though
  // inside each day, and reweighted, they read the same: the bars alone
  // would show a gap the run did not find.
  it("says the tested gap when the bars' plain gap would hide it", async () => {
    state.query = loaded(
      withModel({
        with: { value: 54, n: 900, items: 900, ci: 2 },
        without: { value: 86, n: 900, items: 900, ci: 2 },
        effect: 0,
        reweighted_effect: 0,
        p: 1,
        balance: { dimension: [], balanced: true },
      }),
    );
    renderPage();
    openModelProof();
    const proof = screen.getByTestId("why-proof");
    expect(within(proof).queryByTestId("why-unbalanced")).toBeNull();
    const gap = within(proof).getByTestId("why-reweighted");
    expect(gap).toHaveTextContent(/^Within-day gap: 0 points$/);
    fireEvent.mouseOver(gap);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "The gap inside each day",
    );
    // The same note in the chip's popover.
    openModelChip();
    expect(
      within(screen.getByTestId("why-chip-popover")).getByTestId(
        "why-reweighted",
      ),
    ).toHaveTextContent("Within-day gap: 0 points");
  });

  it("shows nothing for alike groups whose gap reads the same reweighted", () => {
    state.query = loaded(
      withModel({
        effect: -1,
        reweighted_effect: -1.02,
        balance: { dimension: [], balanced: true },
      }),
    );
    renderPage();
    openModelProof();
    expect(screen.getByTestId("why-proof")).toBeInTheDocument();
    expect(screen.queryByTestId("why-balance")).toBeNull();
  });

  it("shows only the note when the run kept no reweighted gap", () => {
    state.query = loaded(withModel({ ...unbalanced, reweighted_effect: null }));
    renderPage();
    openModelProof();
    const proof = screen.getByTestId("why-proof");
    expect(within(proof).getByTestId("why-unbalanced")).toBeInTheDocument();
    expect(within(proof).queryByTestId("why-reweighted")).toBeNull();
  });

  it("shows nothing when the run kept no balance check", () => {
    renderPage();
    openModelProof();
    expect(screen.queryByTestId("why-balance")).toBeNull();
    openModelChip();
    expect(screen.queryByTestId("why-balance")).toBeNull();
  });

  it("reads the balance fields only when they have the right type", () => {
    const { result } = withModel({
      effect: "−1",
      reweighted_effect: Number.NaN,
      balance: { balanced: "no" },
    });
    expect(comparisonFor(result, MODEL_EVENT)).toMatchObject({
      effect: null,
      reweighted: null,
      balanced: null,
    });
    expect(
      comparisonFor(withModel(unbalanced).result, MODEL_EVENT),
    ).toMatchObject({ effect: -1, reweighted: -0.4, balanced: false });
  });
});

describe("Word caps", () => {
  it("keeps the proof titles and the balance line short", () => {
    state.query = loaded(
      withModel({
        interaction_grid: MODEL_GRID,
        effect: -1,
        reweighted_effect: -0.4,
        balance: { dimension: [], balanced: false },
      }),
    );
    renderPage();
    // The collapsed row stays a name and a word.
    const row = screen
      .getAllByTestId("why-ruled-out-row")
      .find((item) => item.dataset.lane === "model");
    expect(wordsIn(row)).toBeLessThanOrEqual(4);
    openModelProof();
    const proof = screen.getByTestId("why-proof");
    expect(
      wordsIn(within(proof).getByText("By prompt version and model")),
    ).toBeLessThanOrEqual(6);
    expect(wordsIn(within(proof).getByTestId("why-balance"))).toBeLessThanOrEqual(
      6,
    );
    for (const cell of within(proof).getAllByTestId("why-grid-cell")) {
      expect(wordsIn(cell)).toBeLessThanOrEqual(1);
    }
  });

  it("keeps the model table's title and rows short", () => {
    state.query = loaded(
      modelCause({ also_moved: ALSO_MOVED, sides: MODEL_SIDES }),
    );
    renderPage();
    // The collapsed cause row is still a name and numbers.
    expect(wordsIn(screen.getByTestId("why-cause-row"))).toBeLessThanOrEqual(
      12,
    );
    openModelCause();
    const table = screen.getByTestId("why-model-table");
    expect(
      wordsIn(within(table).getByText("Models on the same days")),
    ).toBeLessThanOrEqual(6);
    for (const row of within(table).getAllByTestId("why-model-row")) {
      expect(wordsIn(row)).toBeLessThanOrEqual(6);
    }
  });
});
