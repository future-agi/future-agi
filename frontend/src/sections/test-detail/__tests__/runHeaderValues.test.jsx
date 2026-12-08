import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

const state = vi.hoisted(() => ({ kpis: undefined, testData: undefined }));

vi.mock("src/hooks/useKpis", () => ({
  default: () => ({ data: state.kpis }),
}));
vi.mock("src/hooks/useTestRunDetails", () => ({
  default: () => ({ data: state.testData }),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ executionId: "exec-1", testId: "test-1" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("../context/TestDetailContext", () => ({
  useTestDetail: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../../test/common", () => ({
  useCancelExecution: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/api/tests/testDetails", () => ({
  useRerunTest: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../TestDetailBreadcrumb", () => ({ default: () => null }));
vi.mock("../../test/CallLogs/CallStatus", () => ({ default: () => null }));

import TestRunDetailHeader from "../TestRunDetailHeader";

const renderHeader = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TestRunDetailHeader />
    </QueryClientProvider>,
  );

const testData = {
  created_at: "2026-11-20T08:00:00Z",
  scenarios: [{ id: "only-one" }],
};

describe("the run header", () => {
  beforeEach(() => {
    state.kpis = undefined;
    state.testData = testData;
  });

  it("shows the run's own scenario count, not the test's scenario list", () => {
    state.kpis = { total_calls: 5, scenario_count: 5, started_at: null };
    renderHeader();
    expect(screen.getByText("Scenarios: 5")).toBeInTheDocument();
  });

  it("falls back to the test's scenarios when the run has no count", () => {
    state.kpis = { total_calls: 0, scenario_count: null, started_at: null };
    renderHeader();
    expect(screen.getByText("Scenarios: 1")).toBeInTheDocument();
  });

  it("shows the run's own start, not when the test was made", () => {
    state.kpis = {
      total_calls: 5,
      scenario_count: 5,
      started_at: "2026-12-03T16:33:19Z",
    };
    renderHeader();
    const start = screen.getByText(/^Run Start: /);
    expect(start.textContent).toMatch(/03-12-2026/);
    expect(start.textContent).not.toMatch(/20-11-2026/);
  });

  it("shows no start for a run that has not started", () => {
    state.kpis = { total_calls: 0, scenario_count: null, started_at: null };
    renderHeader();
    expect(screen.queryByText(/^Run Start: /)).not.toBeInTheDocument();
  });

  it("uses the test's creation only when the KPIs carry no start at all", () => {
    state.kpis = { total_calls: 5 };
    renderHeader();
    expect(screen.getByText(/^Run Start: /).textContent).toMatch(/20-11-2026/);
  });

  it("shows no start before the KPIs load", () => {
    renderHeader();
    expect(screen.queryByText(/^Run Start: /)).not.toBeInTheDocument();
  });
});
