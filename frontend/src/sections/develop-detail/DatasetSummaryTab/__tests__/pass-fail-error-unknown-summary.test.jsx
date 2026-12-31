import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { getPassFailChartData, summarizePassFailEval } from "../chartData";
import StackBarChart from "../ChartsContainer/StackBarChart";
import EvalsCardGraphs from "../EvalsCard/EvalsCardGraphs";

const apexCalls = [];
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    apexCalls.push(props);
    return (
      <div data-testid="mock-apex-chart">{JSON.stringify(props.series)}</div>
    );
  },
}));

vi.mock("../CriticalIssues", () => ({
  default: () => <div data-testid="mock-critical-issues" />,
}));

vi.mock("../ChartsContainer/RedarChart", () => ({
  default: () => <div data-testid="mock-radar-chart" />,
}));

vi.mock("../ChartsContainer/ColumnBarChart", () => ({
  default: () => <div data-testid="mock-column-bar-chart" />,
}));

describe("OME-2805: Dataset Summary pass/fail/error/unknown display", () => {
  it("getPassFailChartData emits 4 segments [pass, fail, error, unknown] and counts", () => {
    const { graphLabels, graphData } = getPassFailChartData([
      {
        id: "metric-1",
        name: "Hallucination",
        total_cells: 10,
        output: {
          pass: 50,
          fail: 20,
          error: 20,
          unknown: 10,
          pass_count: 5,
          fail_count: 2,
          error_count: 2,
          unknown_count: 1,
          status: "error",
        },
      },
    ]);

    expect(graphLabels).toEqual(["Hallucination"]);
    expect(graphData[0].value).toEqual([50, 20, 20, 10]);
    expect(graphData[0].counts).toEqual({
      pass: 5,
      fail: 2,
      error: 2,
      unknown: 1,
    });
    expect(graphData[0].status).toBe("error");
  });

  it("draws shares of all cells while the pass rate covers the scored cells", () => {
    const item = {
      id: "eval-1",
      name: "Hallucination",
      output_type: "Pass/Fail",
      total_pass_rate: "100.00",
      total_fail_rate: "0.00",
      total_error_rate: "50.00",
      total_unknown_rate: "0.00",
      total_error_count: 50,
      total_unknown_count: 0,
      status: "error",
      result: [
        {
          id: "metric-1",
          name: "Hallucination",
          total_cells: 100,
          output: {
            pass: "100.00",
            fail: "0.00",
            error: "50.00",
            unknown: "0.00",
            pass_count: 50,
            fail_count: 0,
            error_count: 50,
            unknown_count: 0,
            status: "error",
          },
        },
      ],
    };

    expect(summarizePassFailEval(item).average).toBe(100);
    expect(getPassFailChartData(item.result).graphData[0].value).toEqual([
      50, 0, 50, 0,
    ]);
  });

  it("summarizePassFailEval marks empty data as unknown instead of 0%", () => {
    const summary = summarizePassFailEval({
      id: "eval-empty",
      name: "Groundedness",
      output_type: "Pass/Fail",
      total_pass_rate: null,
      status: "unknown",
      result: [],
    });

    expect(summary.status).toBe("unknown");
    expect(summary.isEmpty).toBe(true);
    expect(summary.average).toBeNull();
  });

  it("EvalsCardGraphs renders error and unknown counts/segments in StackBarChart and sidebar", () => {
    apexCalls.length = 0;
    const data = [
      {
        id: "eval-1",
        name: "Hallucination",
        output_type: "Pass/Fail",
        isVisible: true,
        total_pass_rate: 50,
        total_fail_rate: 20,
        total_error_rate: 20,
        total_unknown_rate: 10,
        total_error_count: 2,
        total_unknown_count: 1,
        status: "error",
        result: [
          {
            id: "col-1",
            name: "Hallucination col",
            total_cells: 10,
            output: {
              pass: 50,
              fail: 20,
              error: 20,
              unknown: 10,
              pass_count: 5,
              fail_count: 2,
              error_count: 2,
              unknown_count: 1,
              status: "error",
            },
          },
        ],
      },
    ];

    render(
      <EvalsCardGraphs
        data={data}
        isPending={false}
        isLoading={false}
        showCriticalIssues={false}
        mode="develop"
      />,
    );

    expect(screen.getByTestId("eval-header-average")).toHaveTextContent("50%");
    expect(screen.getByTestId("eval-header-error")).toHaveTextContent(
      "Error: 20% (2)",
    );
    expect(screen.getByTestId("eval-header-unknown")).toHaveTextContent(
      "Unknown: 10% (1)",
    );
    expect(screen.getByTestId("radar-eval-summary-0")).toHaveTextContent(
      "50 %",
    );
    expect(screen.getByTestId("radar-eval-breakdown-0")).toHaveTextContent(
      "Error: 20% (2) · Unknown: 10% (1)",
    );

    const lastCall = apexCalls[apexCalls.length - 1];
    expect(lastCall.series).toEqual([
      { name: "Pass", data: [50] },
      { name: "Fail", data: [20] },
      { name: "Error", data: [20] },
      { name: "Unknown", data: [10] },
    ]);
  });

  it("renders a visible unknown state for empty Pass/Fail data", () => {
    const emptyData = [
      {
        id: "eval-empty",
        name: "Safety",
        output_type: "Pass/Fail",
        isVisible: true,
        total_pass_rate: null,
        total_error_rate: null,
        total_unknown_rate: null,
        total_error_count: 0,
        total_unknown_count: 0,
        status: "unknown",
        result: [],
      },
    ];

    render(
      <EvalsCardGraphs
        data={emptyData}
        isPending={false}
        isLoading={false}
        showCriticalIssues={false}
        mode="develop"
      />,
    );

    expect(screen.getByTestId("eval-header-average")).toHaveTextContent(
      "Unknown",
    );
    expect(screen.getByTestId("pass-fail-unknown-state")).toHaveTextContent(
      /Unknown/i,
    );
    expect(screen.getByTestId("radar-eval-summary-0")).toHaveTextContent(
      "Unknown",
    );
  });

  it("StackBarChart renders 0% pass rate cleanly when average is 0 and cells are scored", () => {
    render(
      <StackBarChart
        data={[
          {
            id: "m1",
            name: "Strict check",
            total_cells: 4,
            value: [0, 50, 50, 0],
          },
        ]}
        graphLabels={["Strict check"]}
        headerData={{
          name: "Strict check",
          average: 0,
          errorRate: 50,
          errorCount: 2,
          unknownRate: 0,
          unknownCount: 0,
          totalCells: 4,
          status: "error",
          isEmpty: false,
        }}
      />,
    );

    expect(screen.getByTestId("eval-header-average")).toHaveTextContent("0%");
    expect(screen.getByTestId("eval-header-error")).toHaveTextContent(
      "Error: 50% (2)",
    );
  });
});
