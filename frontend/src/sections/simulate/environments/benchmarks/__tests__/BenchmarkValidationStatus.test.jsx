import { describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import ReadyToRunSection from "../../workspace/run/readiness/ReadyToRunSection";
import { readinessView } from "../../workspace/run/readiness/readinessView";
import ScenarioDrawer from "../../workspace/scenarios/ScenarioDrawer";
import ScenarioDrawerSummary from "../../workspace/scenarios/ScenarioDrawerSummary";
import ScenarioTable from "../../workspace/scenarios/ScenarioTable";

vi.mock("src/api/simulate-environments/readiness", () => ({
  useRecheck: () => ({ mutate: vi.fn(), isPending: false, reset: vi.fn() }),
  useRetryAgentVersion: () => ({ mutate: vi.fn(), isPending: false, reset: vi.fn() }),
}));

vi.mock(
  "src/sections/simulate/environments/workspace/run/readiness/useMissingCredentials",
  () => ({
    default: () => ({
      checking: false,
      missing: [],
      groups: [],
      error: null,
      values: {},
      setValue: vi.fn(),
      submit: vi.fn(),
    }),
  }),
);

const renderWithQuery = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

describe("Benchmark-imported validation status", () => {
  const report = {
    state: "ready",
    pairing: { agent_version: { id: "a1" } },
    checks: [],
    limits: [],
    grading: { gradable: 10, not_gradable: 0 },
  };
  const baseReadinessProps = {
    envId: "env-1",
    picks: { agent: "a1", environment: "e1", suite: "s1" },
    readiness: { data: report, isPending: false, isError: false },
    view: readinessView(report),
    selection: { running: 0, requested: 10, next: "run_unvalidated" },
  };

  it("shows neutral Graded by the benchmark instead of Will run unvalidated for benchmark-imported environments", () => {
    renderWithQuery(<ReadyToRunSection {...baseReadinessProps} isBenchmark />);
    expect(screen.getByText("Graded by the benchmark")).toBeInTheDocument();
    expect(screen.queryByText("Will run unvalidated")).not.toBeInTheDocument();
  });

  it("keeps the Will run unvalidated warning for non-benchmark environments", () => {
    renderWithQuery(
      <ReadyToRunSection {...baseReadinessProps} isBenchmark={false} />,
    );
    expect(screen.getByText("Will run unvalidated")).toBeInTheDocument();
  });

  it("shows Graded by the benchmark in ScenarioDrawerSummary for benchmark tasks and keeps Not proved for authored scenarios", () => {
    const draftRow = {
      id: "row-1",
      name: "Refund task",
      subTasks: [],
      lifecycle: { state: "draft", reason: "not_validated" },
    };

    const { rerender } = render(
      <ScenarioDrawerSummary row={draftRow} isBenchmark />,
    );
    expect(screen.getByText("Graded by the benchmark")).toBeInTheDocument();
    expect(screen.queryByText("Not proved")).not.toBeInTheDocument();
    expect(screen.queryByText("Needs validation")).not.toBeInTheDocument();

    rerender(<ScenarioDrawerSummary row={draftRow} isBenchmark={false} />);
    expect(screen.getByText("Not proved")).toBeInTheDocument();
    expect(screen.getByText("Needs validation")).toBeInTheDocument();
  });

  it("omits lifecycle not-proved warning marks on ScenarioTable rows for benchmark environments while keeping them for non-benchmark environments", () => {
    const rows = [
      {
        id: "scn-1",
        scenarioKey: "scn-1",
        name: "Order cancellation",
        persona: "Customer",
        criteria: "Verify cancellation policy",
        subTasks: [],
        lifecycle: { state: "draft", reason: "not_validated" },
      },
    ];
    const commonProps = {
      rows,
      selectedIds: [],
      onSelectionChange: vi.fn(),
      onOpen: vi.fn(),
      envId: "env-1",
    };

    const { rerender } = render(<ScenarioTable {...commonProps} isBenchmark />);
    expect(screen.queryByTestId("lifecycle-mark")).toBeNull();

    rerender(<ScenarioTable {...commonProps} isBenchmark={false} />);
    expect(screen.getByTestId("lifecycle-mark")).toBeInTheDocument();
  });

  it("hides the proof state and Validate in ScenarioDrawer for benchmark tasks and keeps them for authored scenarios", () => {
    const draftRow = {
      id: "row-1",
      scenarioKey: "refund_task",
      name: "Refund task",
      subTasks: [],
      lifecycle: {
        state: "draft",
        reason: "not_validated",
        must_pass: false,
        negative_controls: [],
        sources: [],
      },
    };
    const drawer = (isBenchmark) => (
      <ScenarioDrawer
        envId="env-1"
        row={draftRow}
        isBenchmark={isBenchmark}
        onClose={vi.fn()}
        onEdit={vi.fn()}
      />
    );

    const { unmount } = renderWithQuery(drawer(true));
    expect(screen.getByText("Graded by the benchmark")).toBeInTheDocument();
    expect(screen.queryByTestId("lifecycle-section")).toBeNull();
    expect(screen.queryByTestId("lifecycle-actions")).toBeNull();
    expect(screen.queryByText("Not proved")).not.toBeInTheDocument();
    unmount();

    renderWithQuery(drawer(false));
    expect(screen.getByTestId("lifecycle-section")).toBeInTheDocument();
    expect(screen.getByTestId("lifecycle-actions")).toBeInTheDocument();
  });
});
