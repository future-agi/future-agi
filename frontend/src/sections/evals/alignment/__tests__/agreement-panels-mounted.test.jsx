import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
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

  it("renders ConfidencePanel probability histogram bins and selects rows on click", () => {
    mockApi.confidenceData = {
      runs: [{ id: "run-1", label: "Support QA · Correctness", dataset_id: "ds-1" }],
      run_id: "run-1",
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
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(screen.getByTestId("w7-confidence")).toBeInTheDocument();
    expect(screen.getByText("3 cells · top-answer probability")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByTestId("w7-bin-1"));
    fireEvent.mouseUp(screen.getByTestId("w7-bin-1"));
    expect(screen.getByTestId("w7-bin-open")).toHaveTextContent("Open rows");
    expect(screen.getByText(/2 rows/i)).toBeInTheDocument();
  });
});
