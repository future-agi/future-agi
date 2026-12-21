import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import DistributionPanel from "../DistributionPanel";
import TrendPanel from "../TrendPanel";
import AgreementPanel from "../AgreementPanel";

const captured = vi.hoisted(() => ({}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/imagine/widgets/WidgetBarChart", () => ({
  default: ({ config }) => {
    captured.bar = config;
    return <div data-testid="bar-chart" />;
  },
}));
vi.mock("src/components/imagine/widgets/WidgetLineChart", () => ({
  default: ({ config }) => {
    captured.line = config;
    return <div data-testid="line-chart" />;
  },
}));
vi.mock("src/components/imagine/widgets/WidgetHeatmap", () => ({
  default: ({ config }) => {
    captured.heatmap = config;
    return <div data-testid="heatmap-chart" />;
  },
}));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    captured.apex = props;
    return <div data-testid={`apex-${props.type}`} />;
  },
}));

const theme = createTheme({ palette: palette("light"), typography });
const wrap = (ui) => render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);

const numericLabel = { id: "a", name: "helpfulness", type: "numeric" };
const otherNumeric = { id: "b", name: "accuracy", type: "numeric" };
const categoryLabel = { id: "c", name: "verdict", type: "categorical" };
const otherCategory = { id: "d", name: "verdict-llm", type: "categorical" };

const agreementBase = {
  pearson: null,
  spearman: null,
  kappa: null,
  accuracy: null,
  labels: [],
  matrix: [],
  points: [],
  points_truncated: false,
  min_overlap: 5,
};

beforeEach(() => {
  Object.keys(captured).forEach((key) => delete captured[key]);
});

describe("DistributionPanel", () => {
  it("shows a numeric histogram with summary numbers", () => {
    wrap(
      <DistributionPanel
        distribution={{
          label: numericLabel,
          kind: "numeric",
          n: 4,
          mean: 6.25,
          min: 2,
          max: 10,
          buckets: [
            { lower: 0, upper: 5, count: 2 },
            { lower: 5, upper: 10, count: 2 },
          ],
          categories: [],
        }}
      />,
    );
    expect(screen.getByTestId("bar-chart")).toBeInTheDocument();
    expect(captured.bar.categories).toEqual(["0–5", "5–10"]);
    expect(screen.getByText("6.25")).toBeInTheDocument();
    expect(screen.getByText("Mean")).toBeInTheDocument();
  });

  it("shows categorical counts", () => {
    wrap(
      <DistributionPanel
        distribution={{
          label: categoryLabel,
          kind: "categorical",
          n: 3,
          mean: null,
          min: null,
          max: null,
          buckets: [],
          categories: [
            { value: "pass", count: 2 },
            { value: "fail", count: 1 },
          ],
        }}
      />,
    );
    expect(captured.bar.categories).toEqual(["pass", "fail"]);
    expect(screen.queryByText("Mean")).toBeNull();
  });

  it("shows an empty state when the range has no scores", () => {
    wrap(
      <DistributionPanel
        distribution={{
          label: numericLabel,
          kind: "numeric",
          n: 0,
          mean: null,
          min: null,
          max: null,
          buckets: [],
          categories: [],
        }}
      />,
    );
    expect(screen.getByText(/No helpfulness scores/i)).toBeInTheDocument();
    expect(screen.queryByTestId("bar-chart")).toBeNull();
  });
});

describe("TrendPanel", () => {
  it("plots the daily mean", () => {
    wrap(
      <TrendPanel
        kind="numeric"
        trend={[
          { date: "2026-11-01", n: 2, mean: 3, ratios: [] },
          { date: "2026-11-02", n: 2, mean: 9.5, ratios: [] },
        ]}
      />,
    );
    expect(screen.getByTestId("line-chart")).toBeInTheDocument();
    expect(captured.line.series).toEqual([
      { name: "Daily mean", data: [3, 9.5] },
    ]);
    expect(screen.getByText(/daily mean/i)).toBeInTheDocument();
  });

  it("plots the daily share per value for categorical scores", () => {
    wrap(
      <TrendPanel
        kind="categorical"
        trend={[
          {
            date: "2026-11-01",
            n: 2,
            mean: null,
            ratios: [
              { value: "up", ratio: 0.5 },
              { value: "down", ratio: 0.5 },
            ],
          },
        ]}
      />,
    );
    expect(captured.line.series.map((s) => s.name)).toEqual(["up", "down"]);
    expect(screen.getByText(/share of scores/i)).toBeInTheDocument();
  });

  it("shows an empty state without points", () => {
    wrap(<TrendPanel kind="numeric" trend={[]} />);
    expect(screen.queryByTestId("line-chart")).toBeNull();
    expect(screen.getByText(/No scores to plot/i)).toBeInTheDocument();
  });
});

describe("AgreementPanel", () => {
  it("shows a scatter with Pearson and Spearman for numeric scores", () => {
    wrap(
      <AgreementPanel
        label={numericLabel}
        agreement={{
          ...agreementBase,
          label: otherNumeric,
          kind: "numeric",
          status: "ok",
          n: 5,
          pearson: 0.8,
          spearman: 0.75,
          points: [
            { x: 1, y: 2, trace_id: "t1" },
            { x: 2, y: 1, trace_id: "t2" },
          ],
        }}
      />,
    );
    expect(screen.getByTestId("apex-scatter")).toBeInTheDocument();
    expect(captured.apex.series[0].data).toEqual([
      [1, 2],
      [2, 1],
    ]);
    expect(screen.getByText("Pearson")).toBeInTheDocument();
    expect(screen.getByText("0.80")).toBeInTheDocument();
    expect(screen.getByText("Spearman")).toBeInTheDocument();
    expect(screen.getByText("0.75")).toBeInTheDocument();
    expect(screen.queryByText(/Cohen/)).toBeNull();
  });

  it("shows a confusion matrix with Cohen's kappa for categorical scores", () => {
    wrap(
      <AgreementPanel
        label={categoryLabel}
        agreement={{
          ...agreementBase,
          label: otherCategory,
          kind: "categorical",
          status: "ok",
          n: 10,
          kappa: 0.6,
          accuracy: 0.8,
          labels: ["fail", "pass"],
          matrix: [
            [4, 1],
            [1, 4],
          ],
        }}
      />,
    );
    expect(screen.getByText("Cohen's kappa")).toBeInTheDocument();
    expect(screen.getByText("0.60")).toBeInTheDocument();
    expect(screen.getByText("80%")).toBeInTheDocument();
    const table = screen.getByRole("table", { name: /confusion matrix/i });
    const rows = within(table).getAllByRole("row");
    // Header + one row per label of the first score.
    expect(rows).toHaveLength(3);
    expect(
      within(rows[1])
        .getAllByRole("cell")
        .map((c) => c.textContent),
    ).toEqual(["4", "1"]);
    expect(screen.queryByText("Pearson")).toBeNull();
  });

  it("explains when too few traces have both scores", () => {
    wrap(
      <AgreementPanel
        label={numericLabel}
        agreement={{
          ...agreementBase,
          label: otherNumeric,
          kind: "numeric",
          status: "insufficient_overlap",
          n: 3,
        }}
      />,
    );
    expect(
      screen.getByText(/Only 3 traces have both scores/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/at least 5/i)).toBeInTheDocument();
    expect(screen.queryByTestId("apex-scatter")).toBeNull();
  });

  it("explains when the scores can't be compared", () => {
    wrap(
      <AgreementPanel
        label={numericLabel}
        agreement={{
          ...agreementBase,
          label: categoryLabel,
          kind: "incompatible",
          status: "incompatible",
          n: 1,
        }}
      />,
    );
    expect(screen.getByText(/can't be compared/i)).toBeInTheDocument();
  });

  it("asks for a second score when none is picked", () => {
    wrap(<AgreementPanel label={numericLabel} agreement={null} />);
    expect(
      screen.getByText(/Pick a second score to compare/i),
    ).toBeInTheDocument();
  });
});
