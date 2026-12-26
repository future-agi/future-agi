import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { agreementPairsForView, kappaStrengthLabel } from "../agreementModel";
import SourceReport from "../SourceReport";
import ConfidencePanel from "../ConfidencePanel";

const mockApi = vi.hoisted(() => ({
  confidenceData: null,
}));

vi.mock("../alignmentApi", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useConfidence: () => ({ data: mockApi.confidenceData }),
  };
});

const theme = createTheme({
  palette: { green: { 500: "#008000" }, red: { 500: "#ff0000" } },
});

const Location = () => {
  const { pathname, search } = useLocation();
  return (
    <output data-testid="location">
      {pathname}
      {search}
    </output>
  );
};

beforeEach(() => {
  mockApi.confidenceData = null;
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    experimentsBasic: true,
    madeReal: ["evals.agreement", "evals.agreementTools"],
  });
});

afterEach(() => {
  setLaunchOverrideForTest(null);
});

describe("Agreement alignment panels & Cohen's kappa breakdown (E737-5)", () => {
  it("classifies Cohen's kappa tiers cleanly", () => {
    expect(kappaStrengthLabel(0.88)).toBe("Almost perfect");
    expect(kappaStrengthLabel(0.72)).toBe("Substantial");
    expect(kappaStrengthLabel(0.5)).toBe("Moderate");
    expect(kappaStrengthLabel(0.25)).toBe("Fair");
    expect(kappaStrengthLabel(0.05)).toBe("Slight");
    expect(kappaStrengthLabel(-0.1)).toBe("Poor");
    expect(kappaStrengthLabel(null)).toBeNull();
  });

  it("normalizes scalar API pairs so confusion matrix cells enable row drilldown", () => {
    const rawPairs = [
      { row_id: "r1", human: "Pass", judge: "Pass" },
      { row_id: "r2", human: "Pass", judge: "Pass" },
      { row_id: "r3", human: "Fail", judge: "Pass" },
      { row_id: "r4", human: "Fail", judge: "Fail" },
    ];
    const normalized = agreementPairsForView(rawPairs);
    const report = {
      source: { dataset_id: "ds-1", binding_id: "b-1", label_id: "l-1" },
      n: 4,
      numeric: false,
      accuracy: 0.75,
      kappa: 0.5,
      labels: ["Fail", "Pass"],
      matrix: [
        [1, 1],
        [0, 2],
      ],
      per_label: [
        { label: "Fail", precision: 1, recall: 0.5, f1: 2 / 3, support: 2 },
        { label: "Pass", precision: 2 / 3, recall: 1, f1: 0.8, support: 2 },
      ],
    };

    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <SourceReport report={report} pairs={normalized} />
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(screen.getByTestId("w7-headline")).toHaveTextContent(
      "Accuracy 75% · κ 0.50 · n 4",
    );
    expect(screen.getByTestId("w7-kappa-strength")).toHaveTextContent(
      "Moderate (κ) · 3/4 exact match",
    );
    expect(screen.getByTestId("w7-cell-Pass-Pass")).not.toBeDisabled();
    expect(screen.getByTestId("w7-cell-Fail-Pass")).not.toBeDisabled();
    expect(screen.getByTestId("w7-cell-Pass-Fail")).toBeDisabled();
  });

  it("renders ConfidencePanel probability histogram bins and opens the picked dataset rows", () => {
    // confidence_report: a "run" is a dataset's evaluation, named by its id.
    mockApi.confidenceData = {
      runs: [
        {
          id: "metric-1",
          label: "Support QA · Correctness",
          dataset_id: "ds-1",
          experiment_id: null,
        },
      ],
      run_id: "metric-1",
      n: 3,
      bins: [
        { x0: 0.0, x1: 0.5, count: 1, row_ids: ["r1"] },
        { x0: 0.5, x1: 1.0, count: 2, row_ids: ["r2", "r3"] },
      ],
    };

    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <ConfidencePanel templateId="tpl-1" />
          <Location />
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(screen.getByTestId("w7-confidence")).toBeInTheDocument();
    expect(screen.getByText("3 cells · top-answer probability")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByTestId("w7-bin-1"));
    fireEvent.mouseUp(screen.getByTestId("w7-bin-1"));
    expect(screen.getByTestId("w7-bin-open")).toHaveTextContent("Open rows");
    expect(screen.getByText(/2 rows/i)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("w7-bin-open"));
    const url = new URL(
      screen.getByTestId("location").textContent,
      "https://example.test",
    );
    expect(url.pathname).toBe("/dashboard/develop/ds-1");
    expect(url.searchParams.has("runs")).toBe(false);
    expect(JSON.parse(url.searchParams.get("filters"))).toEqual([
      {
        column_id: "system:row_ids",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["r2", "r3"],
          label: "confidence 0.5–1.0",
        },
      },
    ]);
  });

  it("offers no link for more picked rows than the dataset grid can open", () => {
    const rowIds = (from, count) =>
      Array.from(
        { length: count },
        (_, i) =>
          `00000000-0000-4000-8000-${String(from + i).padStart(12, "0")}`,
      );
    mockApi.confidenceData = {
      runs: [
        {
          id: "metric-1",
          label: "Support QA · Correctness",
          dataset_id: "ds-1",
          experiment_id: null,
        },
      ],
      run_id: "metric-1",
      n: 301,
      bins: [
        { x0: 0.0, x1: 0.5, count: 150, row_ids: rowIds(0, 150) },
        { x0: 0.5, x1: 1.0, count: 151, row_ids: rowIds(150, 151) },
      ],
    };

    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <ConfidencePanel templateId="tpl-1" />
        </MemoryRouter>
      </ThemeProvider>,
    );

    fireEvent.mouseDown(screen.getByTestId("w7-bin-1"));
    fireEvent.mouseUp(screen.getByTestId("w7-bin-1"));
    expect(screen.getByTestId("w7-bin-pick")).toHaveTextContent(
      "151 rows · confidence 0.5–1.0 · the dataset can open up to 150 picked rows",
    );
    expect(screen.queryByTestId("w7-bin-open")).toBeNull();

    fireEvent.mouseDown(screen.getByTestId("w7-bin-0"));
    fireEvent.mouseUp(screen.getByTestId("w7-bin-0"));
    expect(screen.getByTestId("w7-bin-pick").textContent).toBe(
      "150 rows · confidence 0.0–0.5",
    );
    expect(screen.getByTestId("w7-bin-open")).toBeInTheDocument();
  });
});
