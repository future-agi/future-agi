// The execution on screen and the "Executions" picker, which can take it, or
// one before it, out of the selection. The answer is the one of
// RunTestEvalSummaryComparisonView: a list for each execution that was asked
// for (futureagi/simulate/tests/eval_summary_payloads.json, "comparison").
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: mocks.get },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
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

import { useSelectedExecutionsStore } from "../../states";
import TestAnalyticsView from "../TestAnalyticsView";

const RATES = {
  "a0000000-0000-0000-0000-00000000001f": 40,
  "b0000000-0000-0000-0000-000000000020": 90,
  "c0000000-0000-0000-0000-000000000021": 10,
};
const [FIRST, SECOND, THIRD] = Object.keys(RATES);
const gate = (total_pass_rate) => ({
  name: "Payload gate",
  id: "00000000-0000-0000-0000-00000000000b",
  output_type: "Pass/Fail",
  result: [
    {
      name: null,
      id: "00000000-0000-0000-0000-000000000015",
      total_cells: 10,
      output: {
        pass: total_pass_rate,
        fail: 100 - total_pass_rate,
        pass_count: total_pass_rate / 10,
        fail_count: 10 - total_pass_rate / 10,
        not_applicable_count: 0,
        inconclusive_count: 0,
      },
    },
  ],
  total_pass_rate,
});

const show = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["test-runs-executions", "t1", ""], {
    pages: [{ results: Object.keys(RATES).map((id) => ({ id })) }],
    pageParams: [1],
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={["/dashboard/simulate/test/t1"]}>
          <Routes>
            <Route
              path="/dashboard/simulate/test/:testId"
              element={<TestAnalyticsView />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};
const select = (ids) =>
  act(() =>
    useSelectedExecutionsStore
      .getState()
      .setSelectedExecutions(ids.map((id) => ({ id }))),
  );

beforeEach(() => {
  mocks.get.mockImplementation(async (_url, { params }) => ({
    data: {
      status: true,
      result: Object.fromEntries(
        JSON.parse(params.execution_ids).map((id) => [id, [gate(RATES[id])]]),
      ),
    },
  }));
  useSelectedExecutionsStore.setState({
    selectedExecutions: Object.keys(RATES).map((id) => ({ id })),
  });
});

describe("Test analytics: the execution on screen", () => {
  it("goes back to the comparison when it is taken out", async () => {
    show();
    fireEvent.click(await screen.findByText("Execution: c0000000"));
    expect(await screen.findByText("Payload gate: 10")).toBeInTheDocument();

    select([FIRST, SECOND]);
    expect(await screen.findByText("Payload gate: 65")).toBeInTheDocument();
    expect(screen.queryByText(/No evaluation results/)).toBeNull();
  });

  it("stays when one before it is taken out", async () => {
    show();
    fireEvent.click(await screen.findByText("Execution: b0000000"));
    expect(await screen.findByText("Payload gate: 90")).toBeInTheDocument();

    select([SECOND, THIRD]);
    expect(await screen.findByText("Payload gate: 90")).toBeInTheDocument();
    expect(screen.queryByText("Payload gate: 10")).toBeNull();
  });
});
