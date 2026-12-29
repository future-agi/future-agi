import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import axios from "src/utils/axios";

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { costFactorsModel, countWords, formatPercentChange } from "../whyApi";
import FactorBars from "../FactorBars";
import WhyPage from "../WhyPage";
import {
  COST_PROMPT_EVENT,
  GATEWAY_EVENT,
  costOverlapExplanation,
  costSplit,
  explanation,
} from "./whyFixtures";

// The split as the server saves it once it names the change each factor
// moved with: the prompt for the tokens a run takes, the gateway route for
// the price per token (the design's story E).
function namedSplit() {
  const { split } = costSplit();
  const { tokens_per_trace: tokens, cost_per_token: price } = split.factors;
  return costSplit({
    factors: {
      tokens_per_trace: {
        ...tokens,
        event_id: COST_PROMPT_EVENT,
        lane: "prompt",
      },
      cost_per_token: { ...price, event_id: GATEWAY_EVENT, lane: "gateway" },
    },
  });
}

const light = createTheme({ palette: palette("light") });
const dark = createTheme({ palette: palette("dark") });
const URL = "/dashboard/insights/p1/reports/why/e1";
const READ_URL = "/tracer/why/explanations/e1/";

// The page reads the explanation through its own query and contract path,
// and only the HTTP read answers here, with `data`; any other read answers
// with an empty list. The read waits on the contract regeneration that adds
// its path: until then apiPath() refuses it before this answers.
let get = null;
async function renderPage(data) {
  get = vi.spyOn(axios, "get").mockImplementation(async (url) => ({
    data: { status: true, result: url === READ_URL ? data : [] },
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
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
  await screen.findByRole("region", { name: "The answer" });
  expect(get).toHaveBeenCalledWith(READ_URL, expect.anything());
}

const renderBars = (model, { theme = light } = {}) =>
  render(
    <ThemeProvider theme={theme}>
      <FactorBars model={model} />
    </ThemeProvider>,
  );

function wordsIn(element) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let words = 0;
  while (walker.nextNode()) words += countWords(walker.currentNode.textContent);
  return words;
}

// The overlap on cost with the saved split's factors replaced.
const withFactors = (factors) =>
  costOverlapExplanation({ result: { decompose: costSplit({ factors }) } });

// The model for two factors' changes, the whole change read from them.
const fromFactors = (tokens, price) =>
  costFactorsModel(
    costOverlapExplanation({
      result: {
        decompose: costSplit({
          before: null,
          after: null,
          factors: {
            tokens_per_trace: {
              before: 1000,
              after: 1000 * (1 + tokens),
              change: tokens,
            },
            cost_per_token: {
              before: 2e-6,
              after: 2e-6 * (1 + price),
              change: price,
            },
          },
        }),
      },
    }),
  );

const factorRows = () => screen.getAllByTestId("why-factor");

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});

afterEach(() => {
  get?.mockRestore();
  get = null;
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("formatPercentChange", () => {
  it.each([
    [0.09, "+9%"],
    [0.1249, "+12%"],
    [-0.12, "−12%"],
    [0.004, "+0.4%"],
    // Under a tenth of a percent, but not nothing, either way.
    [0.0004, "+<0.1%"],
    [-0.0004, "−<0.1%"],
    [0, "0%"],
    [null, "–"],
  ])("writes %s as %s", (change, text) => {
    expect(formatPercentChange(change)).toBe(text);
  });
});

describe("costFactorsModel", () => {
  it("reads both factors in their order, from a split whose costs are their products", () => {
    const { split } = costSplit();
    // Tokens per run times price per token on each side: 18,400 × $0.0000025
    // and 20,056 × $0.0000028.
    expect(split.before).toBeCloseTo(0.046, 12);
    expect(split.after).toBeCloseTo(0.0561568, 12);
    expect(split.delta).toBeCloseTo(0.0101568, 12);
    const model = costFactorsModel(costOverlapExplanation());
    const rows = model.rows.map((row) => [row.label, row.changeText]);
    expect(rows).toEqual([
      ["Tokens per run", "+9%"],
      ["Price per token", "+12%"],
    ]);
    expect(model.totalText).toBe("+22%");
    expect(model.total).toBeCloseTo(0.2208, 6);
    expect(model.total).toBeCloseTo(1.09 * 1.12 - 1, 9);
  });

  it("sizes the bars by their log ratios, which add up to the whole change", () => {
    const [tokens, price] = costFactorsModel(costOverlapExplanation()).rows;
    const whole = Math.log1p(0.2208);
    expect(tokens.width).toBeCloseTo((Math.log1p(0.09) / whole) * 100, 6);
    expect(price.width).toBeCloseTo((Math.log1p(0.12) / whole) * 100, 6);
    expect(tokens.width + price.width).toBeCloseTo(100, 6);
  });

  it("gives the longer bar to the factor that moved cost per run more, when the two pull apart", () => {
    // Tokens per run double and price per token falls 60%: cost per run
    // falls 20%, so the price's bar is the longer, though 60 is under 100.
    const model = fromFactors(1, -0.6);
    expect(model.totalText).toBe("−20%");
    expect(model.rows.map((row) => row.changeText)).toEqual(["+100%", "−60%"]);
    const [tokens, price] = model.rows;
    expect(price.width).toBe(100);
    expect(tokens.width).toBeCloseTo((Math.log(2) / -Math.log(0.4)) * 100, 6);
    expect(tokens.width).toBeLessThan(price.width);
  });

  it("takes the whole change from the factors without the split's totals", () => {
    const explained = costOverlapExplanation({
      result: { decompose: costSplit({ before: null, after: null }) },
    });
    const model = costFactorsModel(explained);
    expect(model.total).toBeCloseTo(1.09 * 1.12 - 1, 9);
    expect(model.totalText).toBe("+22%");
  });

  it("reads a topic's cost per session from the factors beside its split", () => {
    const base = costOverlapExplanation();
    const { split } = costSplit();
    const topic = costOverlapExplanation({
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "cost_per_session" },
      },
      result: {
        decompose: {
          segment_key: "attr:channel",
          split: { delta: split.delta, segments: [] },
          factors: { factors: split.factors, before: 0.046, after: 0.0561568 },
        },
      },
    });
    const model = costFactorsModel(topic);
    expect(model.rows.map((row) => row.changeText)).toEqual(["+9%", "+12%"]);
    expect(model.totalText).toBe("+22%");
    // A topic's cost is per session, and the tokens row says so.
    expect(model.per).toBe("session");
    expect(model.rows.map((row) => row.label)).toEqual([
      "Tokens per session",
      "Price per token",
    ]);
    expect(costFactorsModel(base).per).toBe("run");
    // A topic that counts traces costs per trace, as the server divides it.
    const traces = costFactorsModel({
      ...topic,
      request: {
        ...topic.request,
        metric: { ...topic.request.metric, unit: "traces" },
      },
    });
    expect(traces.per).toBe("trace");
    expect(traces.rows[0].label).toBe("Tokens per trace");
    // Another of a topic's measures has no cost split.
    const rate = costOverlapExplanation({
      request: {
        ...base.request,
        metric: { type: "topic_measure", id: "resolution_rate" },
      },
    });
    expect(costFactorsModel(rate)).toBeNull();
  });

  // The design tags each factor with the lane of the change it moved with.
  // The server names it (one change among those that landed together that
  // can move the factor); the page shows only what the server named.
  it("tags each factor with the lane of the change the server named for it", () => {
    const [tokens, price] = costFactorsModel(
      costOverlapExplanation({ result: { decompose: namedSplit() } }),
    ).rows;
    expect([tokens.lane, price.lane]).toEqual(["prompt", "gateway"]);
    expect(tokens.tip).toBe(
      "Tokens per run · 18,400 → 20,056 tokens · Moved with Prompt coder-v16",
    );
    expect(price.tip).toBe(
      "Price per token · $2.50 → $2.80 per 1M tokens · Moved with Long-run routing",
    );
  });

  it("names no change for a factor the server left unnamed", () => {
    // A split saved before the server named them, or one where two of the
    // changes could move a factor (a prompt and a release both move the
    // tokens a run takes).
    const [tokens, price] = costFactorsModel(costOverlapExplanation()).rows;
    expect([tokens.lane, price.lane]).toEqual([null, null]);
    expect(tokens.tip).toBe("Tokens per run · 18,400 → 20,056 tokens");
    expect(price.tip).toBe("Price per token · $2.50 → $2.80 per 1M tokens");
    // A lane that is not the named change's own is not shown.
    const { split } = namedSplit();
    const wrong = costFactorsModel(
      costOverlapExplanation({
        result: {
          decompose: costSplit({
            factors: {
              ...split.factors,
              cost_per_token: {
                ...split.factors.cost_per_token,
                lane: "model",
              },
            },
          }),
        },
      }),
    );
    expect(wrong.rows.map((row) => row.lane)).toEqual(["prompt", null]);
  });

  it("takes the whole change from the factors when cost was zero before", () => {
    const model = costFactorsModel(
      costOverlapExplanation({
        result: { decompose: costSplit({ before: 0, after: 0.06 }) },
      }),
    );
    expect(model.total).toBeCloseTo(1.09 * 1.12 - 1, 9);
  });

  it.each([
    ["an eval metric", { request: explanation().request }],
    [
      "a span metric that is not cost",
      {
        request: {
          ...explanation().request,
          metric: { type: "system_metric", id: "error_rate" },
        },
      },
    ],
  ])("is null for %s", (_label, rest) => {
    expect(costFactorsModel(costOverlapExplanation(rest))).toBeNull();
  });

  it.each([
    ["a cause verdict", { verdict: { kind: "cause", headline: "x" } }],
    ["no verdict", { verdict: null }],
    ["no split saved", { decompose: null }],
    ["a split with no factors", { decompose: costSplit({ factors: null }) }],
    [
      "one factor only",
      {
        decompose: costSplit({
          factors: {
            tokens_per_trace: { before: 1, after: 2, change: 1 },
            cost_per_token: null,
          },
        }),
      },
    ],
    [
      "a factor with no change",
      {
        decompose: costSplit({
          factors: {
            tokens_per_trace: { before: 1, after: 2, change: "big" },
            cost_per_token: { before: 1, after: 2, change: 1 },
          },
        }),
      },
    ],
    [
      "a factor that fell to nothing",
      {
        decompose: costSplit({
          factors: {
            tokens_per_trace: { before: 1, after: 0, change: -1 },
            cost_per_token: { before: 1, after: 2, change: 1 },
          },
        }),
      },
    ],
  ])("is null for %s", (_label, result) => {
    expect(costFactorsModel(costOverlapExplanation({ result }))).toBeNull();
  });
});

describe("FactorBars", () => {
  it("shows a row per factor: its name and its change, with no source chip", () => {
    renderBars(costFactorsModel(costOverlapExplanation()));
    const rows = factorRows();
    expect(rows[0]).toHaveTextContent(/^Tokens per run\+9%$/);
    expect(rows[1]).toHaveTextContent(/^Price per token\+12%$/);
    expect(rows[0]).toHaveAccessibleName("Tokens per run, +9%");
    expect(screen.queryByTestId("why-factor-lane")).toBeNull();
    rows.forEach((row) => expect(row).not.toHaveAttribute("data-lane"));
    // The width is set through `sx`, so it is in the stylesheet, not inline,
    // and it is a share of the track: a percent, never pixels.
    const widths = screen
      .getAllByTestId("why-factor-bar")
      .map((bar) => getComputedStyle(bar).width);
    widths.forEach((width) => expect(width).toMatch(/^\d+(\.\d+)?%$/));
    const whole = Math.log1p(0.2208);
    expect(parseFloat(widths[0])).toBeCloseTo(
      (Math.log1p(0.09) / whole) * 100,
      3,
    );
    expect(parseFloat(widths[1])).toBeCloseTo(
      (Math.log1p(0.12) / whole) * 100,
      3,
    );
  });

  it("tags a row with its lane's chip when the server named its change", () => {
    renderBars(
      costFactorsModel(
        costOverlapExplanation({ result: { decompose: namedSplit() } }),
      ),
    );
    const rows = factorRows();
    expect(rows[0]).toHaveAttribute("data-lane", "prompt");
    expect(rows[1]).toHaveAttribute("data-lane", "gateway");
    expect(
      screen.getAllByTestId("why-factor-lane").map((chip) => chip.textContent),
    ).toEqual(["Prompt", "Gateway"]);
    expect(rows[0]).toHaveAccessibleName("Tokens per run, Prompt, +9%");
    // The names keep room beside their chips, every track starting level;
    // the room holds "Tokens per session" beside a chip.
    for (const name of screen.getAllByTestId("why-factor-name")) {
      expect(name).toHaveStyle({ flexBasis: "208px" });
    }
  });

  it("keeps a name alone to its own room when no row has a chip", () => {
    // Room for "Tokens per session" whole (it was cut at 104 px).
    renderBars(costFactorsModel(costOverlapExplanation()));
    for (const name of screen.getAllByTestId("why-factor-name")) {
      expect(name).toHaveStyle({ flexBasis: "124px" });
    }
  });

  it("keeps to the word budget: a short title, no caption, short rows", () => {
    renderBars(costFactorsModel(costOverlapExplanation()));
    const block = screen.getByTestId("why-factors");
    // The design's title (overlapPicture: "Cost split").
    expect(within(block).getByRole("heading")).toHaveTextContent(
      /^Cost split$/,
    );
    factorRows().forEach((row) => expect(wordsIn(row)).toBeLessThanOrEqual(5));
    expect(wordsIn(block)).toBeLessThanOrEqual(12);
  });

  it("says in the title's ⓘ that the parts multiply into cost per run", async () => {
    renderBars(costFactorsModel(costOverlapExplanation()));
    expect(screen.getByRole("region", { name: "Cost split" })).toBe(
      screen.getByTestId("why-factors"),
    );
    const help = screen.getByRole("button", {
      name: "How to read the cost split",
    });
    fireEvent.mouseOver(help);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "They multiply into the change in cost per run, +22%.",
    );
  });

  it("shows a factor's values in its row's tooltip", async () => {
    renderBars(costFactorsModel(costOverlapExplanation()));
    fireEvent.mouseOver(factorRows()[1]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Price per token · \$2\.50 → \$2\.80 per 1M tokens$/,
    );
  });

  it("shows nothing without a model", () => {
    const { container } = renderBars(null);
    expect(container).toBeEmptyDOMElement();
  });

  it.each([
    ["light", light],
    ["dark", dark],
  ])("draws both bars in one colour on a muted track in %s", (_mode, theme) => {
    // Cost per run rose 22%.
    renderBars(costFactorsModel(costOverlapExplanation()), { theme });
    screen.getAllByTestId("why-factor-bar").forEach((bar) =>
      expect(bar).toHaveStyle({
        backgroundColor: theme.palette.status.danger.solid,
      }),
    );
    screen.getAllByTestId("why-factor-track").forEach((track) =>
      expect(track).toHaveStyle({
        backgroundColor: theme.palette.background.muted,
      }),
    );
    // The ⓘ is the block's only way to its explanation: active ink.
    expect(
      screen.getByRole("button", { name: "How to read the cost split" }),
    ).toHaveStyle({ color: theme.palette.text.secondary });
  });

  it("colours the bars for cost per run that fell, and plainly for one that held", () => {
    const { unmount } = renderBars(fromFactors(-0.1, -0.05));
    screen.getAllByTestId("why-factor-bar").forEach((bar) =>
      expect(bar).toHaveStyle({
        backgroundColor: light.palette.status.success.solid,
      }),
    );
    unmount();
    renderBars(fromFactors(0, 0));
    screen.getAllByTestId("why-factor-bar").forEach((bar) =>
      expect(bar).toHaveStyle({
        backgroundColor: light.palette.text.primary,
      }),
    );
  });

  it("lets the name give up its room on a narrow panel, never the change", () => {
    renderBars(costFactorsModel(costOverlapExplanation()));
    factorRows().forEach((row) => {
      // No room is held for a chip that is not there.
      const name = within(row).getByTestId("why-factor-name");
      expect(name).toHaveStyle({ flexShrink: "1", flexBasis: "124px" });
      expect(name.children).toHaveLength(1);
      expect(within(row).getByTestId("why-factor-track")).toHaveStyle({
        minWidth: "32px",
      });
      expect(within(row).getByTestId("why-factor-change")).toHaveStyle({
        flexShrink: "0",
        minWidth: "48px",
      });
    });
  });
});

describe("In the answer", () => {
  it("shows the cost split beside the number tiles for an overlap on cost", async () => {
    await renderPage(costOverlapExplanation());
    const block = screen.getByTestId("why-factors");
    const tiles = screen.getByTestId("why-number-tiles");
    // One row holds both, side by side; it wraps only when it runs out of
    // room.
    const row = block.parentElement;
    expect(row).toContainElement(tiles);
    expect(row).toHaveStyle({ flexDirection: "row", flexWrap: "wrap" });
    expect(within(block).getAllByTestId("why-factor")).toHaveLength(2);
  });

  it("colours the split by cost per run, which rose, though total spend fell", async () => {
    // Fewer runs, each dearer: the headline keeps the fall in spend.
    const base = costOverlapExplanation().result;
    await renderPage(
      costOverlapExplanation({
        result: {
          change: {
            ...base.change,
            onset: { ...base.change.onset, direction: "down", delta: -0.02 },
          },
        },
      }),
    );
    expect(screen.getByTestId("why-delta")).toHaveTextContent("↓");
    const block = screen.getByTestId("why-factors");
    within(block)
      .getAllByTestId("why-factor-bar")
      .forEach((bar) =>
        expect(bar).toHaveStyle({
          backgroundColor: light.palette.status.danger.solid,
        }),
      );
  });

  it("shows no cost split for another metric", async () => {
    await renderPage(explanation());
    expect(screen.queryByTestId("why-factors")).toBeNull();
    expect(screen.getByTestId("why-number-tiles")).toBeInTheDocument();
  });

  it("shows no cost split when the split saved no factors", async () => {
    await renderPage(withFactors(null));
    expect(screen.queryByTestId("why-factors")).toBeNull();
    expect(screen.getByTestId("why-number-tiles")).toBeInTheDocument();
  });
});
