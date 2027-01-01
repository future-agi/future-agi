// GET run-tests/{id}/eval-summary-comparison/ as RunTestEvalSummaryComparisonView
// answers it: {} for a test without evaluations, else one list per execution
// (futureagi/simulate/tests/eval_summary_payloads.json, "comparison").
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: mocks.get },
}));
const CHARTS = vi.hoisted(
  () => "src/sections/develop-detail/DatasetSummaryTab/ChartsContainer",
);
vi.mock(`${CHARTS}/RedarChart`, () => ({ default: () => null }));
vi.mock(`${CHARTS}/ColumnBarChart`, () => ({ default: () => null }));
vi.mock(`${CHARTS}/StackBarChart`, () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ headerData }) => (
    // eslint-disable-next-line react/prop-types
    <div>{`${headerData.name}: ${headerData.average}`}</div>
  ),
}));
vi.mock(`${CHARTS}/DonutChart`, () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ headerData }) => (
    // eslint-disable-next-line react/prop-types
    <div>{`${headerData.name}: ${JSON.stringify(headerData.average)}`}</div>
  ),
}));

import { useSelectedExecutionsStore } from "../../states";
import TestAnalyticsEvalsCard from "../TestAnalyticsEvalsCard";

const FIRST = "00000000-0000-0000-0000-00000000001f";
const SECOND = "00000000-0000-0000-0000-000000000020";
const gate = (total_pass_rate) => ({
  name: "Payload gate",
  id: "00000000-0000-0000-0000-00000000000b",
  output_type: "Pass/Fail",
  result: [
    {
      name: null,
      id: "00000000-0000-0000-0000-000000000015",
      total_cells: 2,
      output: {
        pass: total_pass_rate,
        fail: 100 - total_pass_rate,
        pass_count: 1,
        fail_count: 1,
        not_applicable_count: 0,
        inconclusive_count: 0,
      },
    },
  ],
  total_pass_rate,
});
const mood = (total_choices_avg) => ({
  name: "Payload choice",
  id: "00000000-0000-0000-0000-00000000000d",
  output_type: "choices",
  result: [
    {
      name: "Mood",
      id: "00000000-0000-0000-0000-000000000018",
      total_cells: 1,
      output: total_choices_avg ?? {},
      avg_score: null,
    },
  ],
  total_choices_avg,
});

const show = (selectedIndex) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={["/dashboard/simulate/test/t1"]}>
          <Routes>
            <Route
              path="/dashboard/simulate/test/:testId"
              element={<TestAnalyticsEvalsCard selectedIndex={selectedIndex} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
const answer = (result) =>
  mocks.get.mockResolvedValue({ data: { status: true, result } });

beforeEach(() => {
  useSelectedExecutionsStore.setState({
    selectedExecutions: [{ id: FIRST }, { id: SECOND }],
  });
});

describe("Test analytics evaluations", () => {
  it.each([
    ["the comparison", null, "No evaluation results to compare"],
    ["one execution", 0, "No evaluation results for this execution"],
  ])("says that %s has no evaluations", async (_label, index, title) => {
    answer({});
    show(index);
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/column|dataset/i);
  });

  it("shows the results of the execution that is selected", async () => {
    answer({ [FIRST]: [gate(40)], [SECOND]: [gate(90)] });
    show(1);
    expect(await screen.findByText("Payload gate: 90")).toBeInTheDocument();
    expect(screen.queryByText("Payload gate: 40")).toBeNull();
  });

  it("titles a comparison with all executions, not with the first", async () => {
    answer({
      [FIRST]: [gate(40), mood({ warm: 100 })],
      [SECOND]: [gate(90), mood({ cold: 100 })],
    });
    show(null);
    expect(await screen.findByText("Payload gate: 65")).toBeInTheDocument();
    expect(
      await screen.findByText('Payload choice: {"warm":100,"cold":100}'),
    ).toBeInTheDocument();
  });

  // total_choices_avg is null for an execution without a labelled call.
  it("titles a comparison whose first execution has no choices", async () => {
    answer({ [FIRST]: [mood(null)], [SECOND]: [mood({ cold: 100 })] });
    show(null);
    expect(
      await screen.findByText('Payload choice: {"cold":100}'),
    ).toBeInTheDocument();
  });

  it("offers Retry after a failed read instead of calling it empty", async () => {
    mocks.get.mockRejectedValue({ statusCode: 500 });
    show(null);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText(/No evaluation results/)).toBeNull();

    answer({});
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByText("No evaluation results to compare"),
    ).toBeInTheDocument();
  });
});
