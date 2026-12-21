import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import AllRunsTable from "../AllRunsTable";
import { buildAllRunsCsv } from "../allRunsModel";

vi.mock("../../ExperimentSummaryTable", () => ({
  default: () => <div data-testid="mock-summary-table" />,
}));

vi.mock("../../ExperimentSummaryChart/SpiderChartExperiment", () => ({
  default: () => <div data-testid="mock-spider-chart" />,
}));

const sampleAnalysis = {
  dataset_id: "ds-1",
  baseline_run_id: "run-1",
  baseline_label: "Baseline, v1",
  examples_in_view: 20,
  runs: [
    {
      run_id: "run-1",
      label: "Baseline, v1",
      name: "Baseline, v1",
      status: "Completed",
      success_rate: 0.85,
      success_pass: 17,
      success_n: 20,
      success_tasks: 20,
      cost_per_row: 0.012,
      cost_total: 0.24,
      latency_p50_ms: 420,
      latency_p99_ms: 980,
      pass_rate: 0.8,
      pass_rate_pass: 16,
      pass_rate_n: 20,
      pass_rate_evals: 2,
      errored_rows: 1,
      avg_tokens: 350,
    },
    {
      run_id: "run-2",
      label: "=CMD('calc')",
      name: "=CMD('calc')",
      status: "Completed",
      success_rate: null,
      cost_per_row: null,
      cost_total: null,
      latency_p50_ms: null,
      latency_p99_ms: null,
      pass_rate: null,
      errored_rows: 0,
      avg_tokens: null,
    },
  ],
  metrics: [
    {
      key: "eval_accuracy",
      name: "Accuracy",
      family: "eval",
      output_type: "pass_fail",
      per_run: [
        { run_id: "run-1", value: 0.9, n: 20 },
        { run_id: "run-2", value: 0.75, n: 20 },
      ],
      vs_baseline: [],
    },
    {
      key: "eval_formula",
      name: "@Score",
      family: "eval",
      output_type: "score",
      per_run: [{ run_id: "run-1", value: 4.5, n: 20 }],
      vs_baseline: [],
    },
  ],
};

describe("buildAllRunsCsv", () => {
  it("writes RFC-4180 CSV with run-level metrics, evaluator scores, and formula-injection neutralization", () => {
    const csv = buildAllRunsCsv(sampleAnalysis);
    const lines = csv.split("\r\n");

    expect(lines).toHaveLength(3);
    expect(lines[0]).toBe(
      "Run,Status,Success rate,Cost per task,Time per task,Passes every eval,Errors,Time p99,Tokens per task,Total cost,Accuracy,'@Score",
    );
    expect(lines[1]).toContain('"Baseline, v1",Completed,85.0%');
    expect(lines[1]).toContain(",1,980 ms,350 tok,");
    expect(lines[1]).toContain(",90.0%,4.50");
    // Formula-triggering run label is neutralized with a leading single quote
    expect(lines[2].startsWith("'=CMD('calc'),Completed,")).toBe(true);
    expect(lines[2].endsWith(",75.0%,")).toBe(true);
  });

  it("returns header-only CSV when analysis has no runs", () => {
    const csv = buildAllRunsCsv({ runs: [], metrics: [] });
    expect(csv).toBe(
      "Run,Status,Success rate,Cost per task,Time per task,Passes every eval,Errors,Time p99,Tokens per task,Total cost",
    );
  });
});

describe("AllRunsTable CSV export button", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("downloads an RFC-4180 CSV file when Export CSV is clicked", async () => {
    let capturedBlob = null;
    const createObjectURL = vi.fn((blob) => {
      capturedBlob = blob;
      return "blob:all-runs-csv";
    });
    const revokeObjectURL = vi.fn();
    globalThis.URL.createObjectURL = createObjectURL;
    globalThis.URL.revokeObjectURL = revokeObjectURL;
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <AllRunsTable analysis={sampleAnalysis} links={{}} />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const btn = screen.getByTestId("all-runs-export-csv");
    expect(btn).toBeEnabled();
    fireEvent.click(btn);

    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:all-runs-csv");
    expect(capturedBlob).toBeInstanceOf(Blob);
    expect(capturedBlob.type).toBe("text/csv;charset=utf-8");

    const text = await capturedBlob.text();
    expect(text).toContain('"Baseline, v1"');
    expect(text).toContain("'=CMD('calc')");
    expect(text).toContain("Accuracy");
  });

  it("disables Export CSV when there are no runs", () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <AllRunsTable
            analysis={{
              dataset_id: "ds-empty",
              baseline_run_id: null,
              examples_in_view: 0,
              runs: [],
              metrics: [],
            }}
            links={{}}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(screen.getByTestId("all-runs-export-csv")).toBeDisabled();
  });
});
