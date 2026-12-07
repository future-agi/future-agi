import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { format } from "../../detail/analytics/DashboardCharts";

vi.mock("../../StopRunControl", () => ({ default: () => null }));

const { default: SummaryTable } = await import("../SummaryTable");
const { buildSummaryRow } = await import("../summaryData");
const { STATUS_META } = await import("../../runs.constants");

const passCell = (label) => {
  const row = screen.getByText(label).closest("tr");
  // Run, Status, Scenarios, Trials, Simulations, then Pass.
  return within(row).getAllByRole("cell")[5];
};

describe("SummaryTable Pass column", () => {
  it("shows a rate, No score, or a dash, and never a null percentage", () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[
          { id: "a", label: "Run 3", status: "failed", passRate: 60 },
          { id: "b", label: "Run 2", status: "no_score", passRate: null },
          { id: "c", label: "Run 1", status: "cancelled", passRate: null },
        ]}
      />,
    );
    expect(passCell("Run 3")).toHaveTextContent("60%");
    expect(passCell("Run 2")).toHaveTextContent(STATUS_META.no_score.label);
    expect(passCell("Run 1")).toHaveTextContent("-");
  });

  it("rounds a rate as the run's analytics does, so both pages read the same", () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[{ id: "a", label: "Run 3", status: "failed", passRate: 66.67 }]}
      />,
    );
    expect(passCell("Run 3")).toHaveTextContent(format(66.67, "percent"));
    expect(passCell("Run 3")).not.toHaveTextContent("66.67");
  });
});

describe("SummaryTable change from the previous run", () => {
  it("marks scenario pass and flaky against the run before, by the server's change", () => {
    const counts = { passed: 6, flaky: 2, failed: 2, scored: 10 };
    render(
      <SummaryTable
        evals={[]}
        rows={[
          {
            id: "b",
            executionId: "ex-2",
            label: "Run 2",
            scenarioPassRate: 60,
            scenarioCounts: counts,
            previousRunId: "ex-1",
            deltaScenarioPassRate: 12,
            deltaFlaky: -1,
          },
          {
            id: "a",
            executionId: "ex-1",
            label: "Run 1",
            scenarioPassRate: 48,
            scenarioCounts: counts,
            previousRunId: null,
            deltaScenarioPassRate: null,
            deltaFlaky: null,
          },
        ]}
      />,
    );
    expect(screen.getByLabelText("+12 pts vs Run 1")).toBeInTheDocument();
    expect(screen.getByLabelText("−1 vs Run 1")).toBeInTheDocument();
    expect(screen.getAllByLabelText(/ vs /)).toHaveLength(2);
  });

  it("marks no change on a run that scored nothing", () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[
          {
            id: "b",
            executionId: "ex-2",
            label: "Run 2",
            scenarioPassRate: null,
            scenarioCounts: { passed: 0, flaky: 0, failed: 0, scored: 0 },
            previousRunId: "ex-1",
            deltaScenarioPassRate: null,
            deltaFlaky: -13,
          },
          {
            id: "a",
            executionId: "ex-1",
            label: "Run 1",
            scenarioPassRate: 40,
            scenarioCounts: { passed: 2, flaky: 13, failed: 0, scored: 15 },
            previousRunId: null,
          },
        ]}
      />,
    );
    expect(screen.queryByLabelText(/ vs /)).toBeNull();
  });
});

describe("SummaryTable split runs", () => {
  it("tags a run of a split with its own locked version and split", () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[
          {
            id: "a",
            label: "Run 3",
            status: "passed",
            passRate: 80,
            split: "test",
            lockedVersion: { id: "lv2", label: "2026.11.2", locked: true },
          },
          {
            id: "b",
            label: "Run 2",
            status: "passed",
            passRate: 80,
            split: "test",
            lockedVersion: { id: "lv1", label: "2026.11.1", locked: false },
          },
          { id: "c", label: "Run 1", status: "passed", passRate: 80 },
        ]}
      />,
    );
    const row = (label) => screen.getByText(label).closest("tr");
    expect(
      within(row("Run 3")).getByText("Lock 2026.11.2 · Test"),
    ).toBeInTheDocument();
    expect(
      within(row("Run 2")).getByText("Lock 2026.11.1 · Test"),
    ).toBeInTheDocument();
    expect(within(row("Run 1")).queryByText(/^Lock /)).toBeNull();
  });
});

describe("SummaryTable run label", () => {
  it("names the environment and scenario versions a run was pinned to after its agent", () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[
          buildSummaryRow({
            id: "a",
            label: "Run 2",
            status: "completed",
            agentVersion: "v2",
            environmentVersion: { id: "e3", label: "v3" },
            suiteVersion: { id: "s4", label: "v4" },
          }),
          buildSummaryRow({
            id: "b",
            label: "Run 1",
            status: "completed",
            agentVersion: "v1",
          }),
        ]}
      />,
    );
    expect(
      screen.getByText("Run 2 · agent v2 × environment v3 · scenarios v4"),
    ).toBeInTheDocument();
    // A run from before versioning has neither to name.
    expect(screen.getByText("Run 1 · agent v1")).toBeInTheDocument();
  });
});

describe("SummaryTable unfinished calls flag", () => {
  it("shows the flag only on rows with unfinished calls and opens that run once on click", () => {
    const onOpenRun = vi.fn();
    const flaggedRow = buildSummaryRow({
      id: "ex-flagged",
      executionId: "ex-flagged",
      label: "Run 2",
      status: "cancelled",
      runState: "cancelled",
      unfinished: {
        count: 1,
        total: 4,
        reasons: [{ reason: "stopped", count: 1 }],
        resumable: true,
      },
    });
    const cleanRow = buildSummaryRow({
      id: "ex-clean",
      executionId: "ex-clean",
      label: "Run 1",
      status: "passed",
      runState: "finished",
      unfinished: null,
    });

    render(
      <SummaryTable
        evals={[]}
        rows={[flaggedRow, cleanRow]}
        onOpenRun={onOpenRun}
      />,
    );

    const row = (label) => screen.getByText(label).closest("tr");
    const flagButton = within(row("Run 2")).getByRole("button", {
      name: /1 of 4 calls did not finish/,
    });
    expect(flagButton).toBeInTheDocument();
    expect(
      within(row("Run 1")).queryByRole("button", { name: /did not finish/ }),
    ).toBeNull();

    fireEvent.click(flagButton);
    expect(onOpenRun).toHaveBeenCalledTimes(1);
    expect(onOpenRun).toHaveBeenCalledWith(flaggedRow);
  });
});
