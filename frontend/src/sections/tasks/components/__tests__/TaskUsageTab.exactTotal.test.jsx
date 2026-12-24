import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TaskUsageTab from "../TaskUsageTab";

const h = vi.hoisted(() => ({ stats: {}, logs: {} }));

vi.mock("../../hooks/useTaskUsage", () => ({
  useTaskUsageChart: () => ({
    data: { stats: h.stats, chart: [], evals: [] },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useTaskUsageLogs: () => ({
    data: h.logs,
    isLoading: false,
    isFetching: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/sections/evals/components/UsageChart", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/DateTimeRangePicker", () => ({
  default: () => null,
}));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));

// The two answers of get_usage (tracer/views/eval_task.py): the chart's read
// counts the period, the table's (include_summary=false) only up to the row
// after its page.
const summary = (runs, sampled = false) => ({
  total_runs: runs,
  runs_period: runs,
  success_count: runs,
  error_count: 0,
  pass_rate: 100,
  total_runs_is_lower_bound: sampled,
  runs_period_is_lower_bound: sampled,
});
const firstPage = {
  count: 51,
  next: "http://api/tracer/eval-task/get_usage/?page=2",
  previous: null,
  results: [],
  total_pages: 2,
  current_page: 1,
  has_more: true,
  count_is_lower_bound: true,
  page_limit_reached: false,
};

describe("TaskUsageTab: number of runs", () => {
  beforeEach(() => {
    h.stats = summary(111);
    h.logs = firstPage;
  });

  it("shows the period's counted runs, not the row after the page", () => {
    render(<TaskUsageTab taskId="task-1" />);
    expect(screen.getByText("111 total runs")).toBeInTheDocument();
    expect(screen.getByText("1–50 of 111")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next page" })).toBeEnabled();
  });

  it("stays a lower bound when the chart's read was sampled", () => {
    h.stats = summary(5000, true);
    render(<TaskUsageTab taskId="task-1" />);
    expect(screen.getByText("51+ total runs")).toBeInTheDocument();
  });

  it("stays a lower bound when the chart's read is older than the table's", () => {
    h.stats = summary(30);
    render(<TaskUsageTab taskId="task-1" />);
    expect(screen.getByText("51+ total runs")).toBeInTheDocument();
    expect(screen.getByText("1–50 of 51")).toBeInTheDocument();
  });

  it("names the whole count on the last page the server gives", () => {
    h.stats = summary(4000);
    h.logs = {
      ...firstPage,
      next: null,
      has_more: false,
      page_limit_reached: true,
    };
    render(<TaskUsageTab taskId="task-1" />);
    expect(screen.getByText(/showing the most recent 50/i)).toBeInTheDocument();
    expect(screen.getByText("4,000 total runs")).toBeInTheDocument();
    expect(screen.getByText("1–50 of 50")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  });
});
