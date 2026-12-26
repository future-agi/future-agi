/* eslint-disable react/prop-types */
// The evals table on the shape GET dataset/<id>/eval-stats/ answers:
// futureagi/tfc/utils/functions.py get_eval_stats, get_pass_fail_stats and
// get_score_stats. It sends no mean, histogram, threshold, direction or
// failing filters.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import {
  LAYOUT_VERSION,
  layoutKey,
  setLayout,
} from "src/sections/common/ux/oneview/layoutPrefs";
import EvalsCardGraphs from "../EvalsCard/EvalsCardGraphs";
import { DS_EVALS_SURFACE } from "../dsEvalsLayout";
import { flattenEvalStats } from "../summaryApi";

const seen = vi.hoisted(() => ({ evalLinks: null, percentiles: null }));

vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../CriticalIssues", () => ({
  default: ({ evalLinks }) => {
    seen.evalLinks = evalLinks;
    return null;
  },
}));
vi.mock("../ChartsContainer/RedarChart", () => ({ default: () => null }));
vi.mock("../ChartsContainer/ColumnBarChart", () => ({ default: () => null }));
vi.mock("../ChartsContainer/AreaChartWrapper", () => ({
  default: ({ graphLabels }) => {
    seen.percentiles = graphLabels;
    return <div data-testid="percentile-chart" />;
  },
}));

const PERCENTILES = [
  "p5",
  "p10",
  "p20",
  "p30",
  "p40",
  "p50",
  "p60",
  "p70",
  "p80",
  "p90",
  "p95",
  "p100",
];
const passFail = (errorCount) => ({
  name: "correctness_vs_reference",
  total_pass_rate: 50,
  total_fail_rate: 25,
  total_error_rate: 25,
  total_unknown_rate: 0,
  total_error_count: errorCount,
  total_unknown_count: 0,
  status: errorCount ? "error" : "ok",
  result: [
    {
      name: "Answer correctness",
      id: "eval-a",
      total_cells: 8,
      output: {
        pass: 50,
        fail: 25,
        error: 25,
        unknown: 0,
        pass_count: 4,
        fail_count: 2,
        error_count: errorCount,
        unknown_count: 0,
        status: errorCount ? "error" : "ok",
      },
    },
  ],
  output_type: "Pass/Fail",
  id: "template-a",
});
const score = {
  name: "groundedness_policy_kb",
  total_avg: 72,
  result: [
    {
      name: "Policy groundedness",
      id: "eval-b",
      total_cells: 8,
      output: Object.fromEntries(PERCENTILES.map((p, i) => [p, i / 11])),
    },
  ],
  output_type: "score",
  id: "template-b",
};

const mount = (stats, datasetId = "dataset-1") => {
  const data = stats.map((e) => ({ ...e, isVisible: true }));
  render(
    <EvalsCardGraphs
      data={data}
      isPending={false}
      isLoading={false}
      overviewRows={flattenEvalStats(data)}
      datasetId={datasetId}
    />,
  );
};
const cellsOf = (name) =>
  within(
    within(screen.getByRole("table")).getByText(name).closest("tr"),
  ).getAllByRole("cell");

beforeEach(() => {
  seen.evalLinks = null;
  seen.percentiles = null;
});

describe("evals table on what the server sends", () => {
  it("shows the server's error count, and 0 only when it sent 0", () => {
    mount([passFail(2)]);
    // Eval, Pass rate, Scored, Errors, Failing rows.
    expect(cellsOf("Answer correctness")[3]).toHaveTextContent(/^2$/);
  });

  it("keeps a sent 0 as 0", () => {
    mount([passFail(0)]);
    expect(cellsOf("Answer correctness")[3]).toHaveTextContent(/^0$/);
  });

  it("shows a dash for the counts a score eval does not send", () => {
    mount([score]);
    const cells = cellsOf("Policy groundedness");
    expect(cells[3]).toHaveTextContent(/^—$/);
    expect(cells[4]).toHaveTextContent(/^—$/);
    expect(screen.queryByText("No failing rows")).not.toBeInTheDocument();
  });

  it("offers no View rows link when there is no filter to follow", () => {
    mount([passFail(2)]);
    expect(cellsOf("Answer correctness")[4]).toHaveTextContent(/^2 rows fail$/);
    expect(screen.queryByText("View rows")).not.toBeInTheDocument();
    expect(seen.evalLinks["eval-a"]).toEqual({ count: 2, href: null });
  });

  it("has no Mean or Distribution column", () => {
    mount([passFail(2), score]);
    const table = within(screen.getByRole("table"));
    expect(table.getAllByRole("columnheader")).toHaveLength(5);
    expect(table.queryByText("Mean")).not.toBeInTheDocument();
    expect(table.queryByText("Distribution")).not.toBeInTheDocument();
  });

  it("names no direction in the Pass rate card when none is sent", async () => {
    mount([passFail(2), score]);
    fireEvent.mouseEnter(
      within(screen.getByRole("table")).getByText("Pass rate"),
    );
    const help = await screen.findByText(/^Share of scored rows/);
    const card = within(help.closest('[role="tooltip"]'));
    expect(card.queryByText(/is better$/)).not.toBeInTheDocument();
    expect(card.queryByText("Answer correctness")).not.toBeInTheDocument();
  });

  it("drops columns nobody sends from a layout saved with them on", () => {
    setLayout(layoutKey(null, DS_EVALS_SURFACE, "dataset-dir"), {
      v: LAYOUT_VERSION,
      columns: {
        visible: { version: true, direction: true, agreement: true },
        order: ["direction", "agreement", "passRate", "version"],
      },
    });
    mount([passFail(2)], "dataset-dir");
    const table = within(screen.getByRole("table"));
    ["Version", "Dir.", "Judge vs human"].forEach((label) =>
      expect(table.queryByText(label)).not.toBeInTheDocument(),
    );
    expect(cellsOf("Answer correctness")).toHaveLength(5);
  });

  it("draws a score eval's percentiles instead of an empty histogram", () => {
    mount([score]);
    expect(screen.getByTestId("percentile-chart")).toBeInTheDocument();
    expect(seen.percentiles).toHaveLength(PERCENTILES.length);
    expect(screen.queryByText(/rows per score bucket/)).not.toBeInTheDocument();
  });
});
