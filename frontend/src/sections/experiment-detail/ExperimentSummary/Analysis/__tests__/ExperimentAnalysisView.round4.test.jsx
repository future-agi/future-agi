// Compare Summary, round 4: phone cards for latency and price, a persistent
// narrowed line with an undo, visible light skeletons, a list of observed
// failures with links to the failing rows, no dead buttons, AA delta colours.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { TONE_COLOR } from "src/sections/common/Metrics/metricFormat";
import {
  DATASET,
  RUN_A,
  RUN_B,
  RUN_C,
  analysisRead,
  hooks,
  httpFailure,
  idleStats,
  metric,
  renderSummary,
  run,
  setPhone,
  state,
} from "./round3Fixtures";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

const RUNS = [
  run(RUN_A, "#1", "gpt-4o"),
  run(RUN_B, "#2", "gpt-4o-mini"),
  run(RUN_C, "#3", "claude"),
];
const available = { state: "available", reason: null };
const opsMetric = (key, name, perRun, higher = false) => ({
  key,
  name,
  family: "ops",
  higher_is_better: higher,
  per_run: perRun,
  vs_baseline: [RUN_B, RUN_C].map((id) => ({
    run_id: id,
    baseline_run_id: RUN_A,
    delta: 10,
    n: 20,
    n_shared: 20,
    ci95: null,
    p_value: null,
    significant: null,
    availability: available,
  })),
});
const stat = (id, value, p50 = null, p99 = null) => ({
  run_id: id,
  value,
  p50,
  p99,
  n: 20,
  expected_n: 20,
});
const withOps = () => {
  const read = analysisRead({
    runs: RUNS,
    metrics: [
      metric("h", "helpfulness", { [RUN_A]: 0.8, [RUN_B]: 0.7, [RUN_C]: 0.9 }),
    ],
  });
  read.ops = [
    opsMetric("ops:latency", "Latency", [
      stat(RUN_A, 1200, 1100, 1500),
      stat(RUN_B, 900, 800, 1300),
      stat(RUN_C, 1500, 1400, 2100),
    ]),
    opsMetric("ops:cost", "Price", [
      stat(RUN_A, 0.002),
      stat(RUN_B, 0.001),
      stat(RUN_C, 0.004),
    ]),
  ];
  read.runs = read.runs.map((r, i) => ({
    ...r,
    cost_total: [0.04, 0.02, 0.08][i],
    cost_n: 20,
    cost_expected_n: 20,
  }));
  read.availability.ops = available;
  return read;
};

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary latency and price on a phone", () => {
  it("stacks one card per run instead of a table", () => {
    setPhone(true);
    state({ data: withOps() });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const card = screen.getByRole("region", { name: "Latency and price" });
    expect(within(card).queryByRole("table")).toBeNull();
    const list = within(card).getByRole("list", {
      name: "Latency and price by run",
    });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent("gpt-4o");
    ["Median latency (p50)", "99th percentile", "Total price"].forEach(
      (label) => expect(within(items[0]).getByText(label)).toBeVisible(),
    );
    expect(within(items[0]).getByText("$0.040")).toBeVisible();
  });

  it("never lets a value wrap away from its unit", () => {
    setPhone(true);
    state({ data: withOps() });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const card = screen.getByRole("region", { name: "Latency and price" });
    const items = within(card).getAllByRole("listitem");
    const value = within(items[0]).getByText("$0.040");
    expect(value).toHaveStyle({ whiteSpace: "nowrap" });
    expect(within(items[0]).getByText(/^1\.5 s$/)).toHaveStyle({
      whiteSpace: "nowrap",
    });
  });

  it("keeps the table on a wide screen", () => {
    state({ data: withOps() });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const card = screen.getByRole("region", { name: "Latency and price" });
    expect(within(card).getByRole("table")).toBeVisible();
  });
});

describe("compare Summary narrowed line", () => {
  const narrowed = {
    total: 5,
    dropped: ["gpt-4o · baseline (#4)", "llama (#5)"],
  };
  it("says the view is narrowed, names the dropped runs and undoes it", () => {
    const onShowAllRuns = vi.fn();
    state({ data: analysisRead({ runs: RUNS.slice(0, 2), metrics: [] }) });
    renderSummary({ narrowed, onShowAllRuns });
    const line = screen.getByTestId("narrowed-line");
    expect(line).toHaveTextContent(
      "Showing 2 of 5 runs, the ones with every evaluator.",
    );
    expect(line).toHaveTextContent("gpt-4o · baseline (#4)");
    expect(line).toHaveTextContent("llama (#5)");
    fireEvent.click(
      within(line).getByRole("button", { name: "Show all runs" }),
    );
    expect(onShowAllRuns).toHaveBeenCalledTimes(1);
  });

  it("moves the dropped runs into a hover title when more than three", () => {
    const many = {
      total: 7,
      dropped: ["a (#3)", "b (#4)", "c (#5)", "d (#6)", "e (#7)"],
    };
    state({ data: analysisRead({ runs: RUNS.slice(0, 2), metrics: [] }) });
    renderSummary({ narrowed: many, onShowAllRuns: vi.fn() });
    const line = screen.getByTestId("narrowed-line");
    expect(line).not.toHaveTextContent("a (#3)");
    expect(within(line).getByText(/5 runs left out/)).toHaveAttribute(
      "title",
      "a (#3), b (#4), c (#5), d (#6), e (#7)",
    );
  });

  it("shows no line when the view is not narrowed", () => {
    state({ data: analysisRead({ runs: RUNS.slice(0, 2), metrics: [] }) });
    renderSummary();
    expect(screen.queryByTestId("narrowed-line")).toBeNull();
  });
});

describe("compare Summary light skeletons", () => {
  it("draws a visible fill in light mode", () => {
    state({ isLoading: true });
    renderSummary();
    const fill = getComputedStyle(
      screen
        .getAllByTestId("metric-skeleton")[0]
        .querySelector(".MuiSkeleton-root"),
    ).backgroundColor;
    expect(fill).not.toBe("");
    expect(fill).not.toBe("transparent");
    // The stock fill is 11% of the text colour; the page draws at least 14%.
    const alpha = Number(/rgba\(.*,\s*([\d.]+)\)/.exec(fill)?.[1] ?? 1);
    expect(alpha).toBeGreaterThanOrEqual(0.14);
  });
});

describe("compare Summary loading skeleton mirrors the layout", () => {
  it("draws a card header and one line per run, not a single slab", () => {
    state({ isLoading: true });
    renderSummary();
    const card = screen.getAllByTestId("metric-skeleton")[0];
    expect(
      within(card).getByTestId("metric-skeleton-header"),
    ).toBeInTheDocument();
    const pills = screen
      .getByTestId("runs-skeleton")
      .querySelectorAll(".MuiSkeleton-root").length;
    expect(within(card).getAllByTestId("metric-skeleton-row")).toHaveLength(
      pills,
    );
    // each row's name bar has a set width, not the collapsed default
    within(card)
      .getAllByTestId("metric-skeleton-row")
      .forEach((row) => {
        const name = row.querySelectorAll(".MuiSkeleton-root")[1];
        expect(Number.parseFloat(getComputedStyle(name).width)).toBeGreaterThan(
          60,
        );
      });
    card.querySelectorAll(".MuiSkeleton-root").forEach((bar) => {
      const h = Number.parseFloat(getComputedStyle(bar).height || "0");
      expect(h).toBeLessThanOrEqual(32);
    });
  });

  it("shows the two pickers as a labelled skeleton row", () => {
    state({ isLoading: true });
    renderSummary();
    expect(screen.getByTestId("pickers-skeleton")).toBeInTheDocument();
  });
});

describe("compare Summary observed failures", () => {
  const withFailures = () => {
    const read = analysisRead({
      runs: RUNS,
      metrics: [
        metric("h", "helpfulness", {
          [RUN_A]: 0.8,
          [RUN_B]: 0.7,
          [RUN_C]: 0.9,
        }),
      ],
    });
    read.observed_failures = {
      groups: [
        { run_id: RUN_B, metric: "h", failed_trials: 6, assessed_trials: 20 },
        { run_id: RUN_C, metric: "h", failed_trials: 2, assessed_trials: 20 },
      ],
      total: 2,
      has_more: false,
      availability: available,
    };
    return read;
  };
  it("lists each group with its count and a link to the failing rows", () => {
    state({ data: withFailures() });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const list = screen.getByRole("list", { name: "Observed failures" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent(
      "gpt-4o-mini (#2): 6 of 20 scored trials failed Helpfulness.",
    );
    const link = within(items[0]).getByRole("link", {
      name: /Show failing rows/,
    });
    const url = new URL(link.getAttribute("href"), "http://app.test");
    expect(url.pathname).toBe(`/dashboard/develop/${DATASET}/compare/data`);
    expect(JSON.parse(url.searchParams.get("filters"))).toEqual([
      { type: "fails", metric: "h", run: RUN_B },
    ]);
  });
});

describe("compare Summary has no dead buttons", () => {
  it("drops Choose winner, Re-score and Download but keeps the Data tab line", () => {
    state({ data: analysisRead({ runs: RUNS, metrics: [] }) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    ["Choose winner", "Re-score", "Download"].forEach((name) =>
      expect(screen.queryByRole("button", { name })).toBeNull(),
    );
    const link = screen.getByRole("link", { name: "Data tab" });
    expect(link.closest('[role="alert"]')).toHaveTextContent(
      /Open the Data tab to .*re-score or download\./,
    );
  });
});

describe("compare Summary dark contrast", () => {
  const channel = (v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  const rgb = (css, over) => {
    if (css.startsWith("#")) {
      const n = parseInt(css.slice(1, 7), 16);
      return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
    }
    const [r, g, b, a = 1] = css.match(/[\d.]+/g).map(Number);
    return [r, g, b].map((x, i) => x * a + over[i] * (1 - a));
  };
  const lum = (c) =>
    0.2126 * channel(c[0]) + 0.7152 * channel(c[1]) + 0.0722 * channel(c[2]);
  const contrast = (fg, bg) => {
    const b = rgb(bg, [0, 0, 0]);
    const f = lum(rgb(fg, b));
    const g = lum(b);
    return (Math.max(f, g) + 0.05) / (Math.min(f, g) + 0.05);
  };
  const theme = { palette: palette("dark") };
  const pick = (token) => {
    if (typeof token === "function") return token(theme);
    const [group, shade] = token.split(".");
    return theme.palette[group]?.[shade] ?? theme.palette[group];
  };
  it.each(["good", "bad", "noise", "neutral"])(
    "draws the %s delta at 4.5:1 on the dark surfaces",
    (tone) => {
      const fg = pick(TONE_COLOR[tone]);
      [
        theme.palette.background.paper,
        theme.palette.background.default,
      ].forEach((bg) => expect(contrast(fg, bg)).toBeGreaterThanOrEqual(4.5));
    },
  );
  it("draws the request line of an error at 4.5:1", () => {
    state({ error: httpFailure(503, "down"), isError: true });
    renderSummary();
    const line = screen.getByText(/Error 503/);
    // The request line reads in the secondary text colour, as the message
    // above it does; the palette keeps that colour at AA in both modes.
    const body = screen.getByText(/could not be read just now/i);
    expect(getComputedStyle(line).color).toBe(getComputedStyle(body).color);
    const secondary = theme.palette.text.secondary;
    [theme.palette.background.paper, theme.palette.background.default].forEach(
      (bg) => expect(contrast(secondary, bg)).toBeGreaterThanOrEqual(4.5),
    );
  });
});
