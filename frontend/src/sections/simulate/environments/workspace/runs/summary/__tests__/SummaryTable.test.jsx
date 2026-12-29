import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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

  it("shows the measured denominator inline when passMeasured is positive", () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[
          {
            id: "a",
            label: "Run 2",
            status: "failed",
            tasks: 40,
            passRate: 75.76,
            passPassed: 25,
            passMeasured: 33,
          },
          {
            id: "b",
            label: "Run 1",
            status: "failed",
            tasks: 10,
            passRate: 80,
            passPassed: 0,
            passMeasured: 0,
          },
        ]}
      />,
    );
    expect(passCell("Run 2")).toHaveTextContent(format(75.76, "percent"));
    expect(passCell("Run 2")).toHaveTextContent("25/33");
    expect(passCell("Run 1")).toHaveTextContent("80%");
    expect(passCell("Run 1")).not.toHaveTextContent("0/0");
  });
});

describe("SummaryTable changes against the baseline run", () => {
  it("measures scenario pass, call pass and flaky against defaultBaseline and marks the baseline row with Baseline", () => {
    const defaultBaseline = {
      id: "a",
      executionId: "ex-1",
      ordinal: 1,
      label: "Run 1",
      passRate: 50,
      scenarioPassRate: 40,
      scenarioCounts: { flaky: 3 },
    };
    render(
      <SummaryTable
        evals={[]}
        rows={[
          {
            id: "c",
            executionId: "ex-3",
            ordinal: 3,
            label: "Run 3",
            passRate: 85,
            scenarioPassRate: 75,
            scenarioCounts: { passed: 7, flaky: 1, failed: 2, scored: 10 },
            environmentVersion: { id: "e1", label: "v1" },
            suiteVersion: { id: "s1", label: "v1" },
            defaultBaseline,
          },
          {
            id: "a",
            executionId: "ex-1",
            ordinal: 1,
            label: "Run 1",
            passRate: 50,
            scenarioPassRate: 40,
            scenarioCounts: { passed: 4, flaky: 3, failed: 3, scored: 10 },
            environmentVersion: { id: "e1", label: "v1" },
            suiteVersion: { id: "s1", label: "v1" },
            defaultBaseline,
          },
        ]}
      />,
    );
    const row = (label) =>
      screen.getByText(new RegExp(`^${label}`)).closest("tr");
    expect(within(row("Run 1")).getByText("Baseline")).toBeInTheDocument();
    expect(within(row("Run 3")).queryByText("Baseline")).toBeNull();
    // Run 3 compares against defaultBaseline (Run 1: 50 / 40 / 3).
    expect(screen.getAllByLabelText("+35 pts vs Run 1")).toHaveLength(2);
    expect(screen.getByLabelText("−2 vs Run 1")).toBeInTheDocument();
  });

  it("marks no change on a run that scored nothing or has no baseline", () => {
    const defaultBaseline = {
      id: "a",
      executionId: "ex-1",
      ordinal: 1,
      label: "Run 1",
      passRate: 40,
      scenarioPassRate: 40,
      scenarioCounts: { flaky: 13 },
    };
    render(
      <SummaryTable
        evals={[]}
        rows={[
          {
            id: "c",
            executionId: "ex-3",
            ordinal: 3,
            label: "Run 3",
            passRate: 80,
            scenarioPassRate: 80,
            scenarioCounts: { passed: 8, flaky: 0, failed: 2, scored: 10 },
            environmentVersion: { id: "e2", label: "v2" },
            suiteVersion: { id: "s1", label: "v1" },
            defaultBaseline: null,
          },
          {
            id: "b",
            executionId: "ex-2",
            ordinal: 2,
            label: "Run 2",
            passRate: null,
            scenarioPassRate: null,
            scenarioCounts: { passed: 0, flaky: 0, failed: 0, scored: 0 },
            environmentVersion: { id: "e1", label: "v1" },
            suiteVersion: { id: "s1", label: "v1" },
            defaultBaseline,
          },
          {
            id: "a",
            executionId: "ex-1",
            ordinal: 1,
            label: "Run 1",
            passRate: 40,
            scenarioPassRate: 40,
            scenarioCounts: { passed: 2, flaky: 13, failed: 0, scored: 15 },
            environmentVersion: { id: "e1", label: "v1" },
            suiteVersion: { id: "s1", label: "v1" },
            defaultBaseline,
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

  it("renders Waiting for capacity with queue position in the Status column", () => {
    const waitingRow = buildSummaryRow({
      id: "ex-waiting",
      executionId: "ex-waiting",
      ordinal: 4,
      label: "Run 4",
      status: "running",
      runState: "waiting_for_capacity",
      capacityQueue: {
        state: "waiting_for_capacity",
        position: 2,
        reason: "platform_capacity",
      },
    });
    render(<SummaryTable evals={[]} rows={[waitingRow]} />);
    const row = screen.getByText("Run 4").closest("tr");
    expect(
      within(row).getByText("Waiting for capacity · 2nd in line"),
    ).toBeInTheDocument();
  });
});

it("keeps a failed adaptation inspectable and links recovery to its composed environment", () => {
  const onOpenRun = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SummaryTable
        evals={[]}
        onOpenRun={onOpenRun}
        rows={[
          buildSummaryRow({
            id: "adapt",
            adaptationJobId: "adapt",
            compositionId: "env",
            label: "Run",
            runState: "failed",
            statusLabel: "Failed",
            statusReason: "No capacity",
            passRate: null,
          }),
        ]}
      />
    </QueryClientProvider>,
  );
  expect(screen.getByText("No capacity")).toBeVisible();
  expect(screen.getByRole("link", { name: "View adaptation" })).toHaveAttribute(
    "href",
    "/dashboard/simulate/environments/adapt?view=adaptation",
  );
  expect(
    screen.getByRole("link", { name: "Open environment runs" }),
  ).toHaveAttribute("href", "/dashboard/simulate/environments/env?tab=runs");
  fireEvent.click(screen.getAllByText("Run").at(-1));
  expect(onOpenRun).toHaveBeenCalledWith(
    expect.objectContaining({ adaptationJobId: "adapt", executionId: null }),
  );
  expect(
    within(screen.getAllByText("Run").at(-1).closest("tr")).getAllByRole(
      "cell",
    )[5],
  ).toHaveTextContent("-");
});

describe("SummaryTable Tokens and Cost columns", () => {
  const cellsFor = (label) =>
    within(screen.getByText(label).closest("tr")).getAllByRole("cell");

  it("renders formatted tokens and credit totals matching Run Detail, falling back to - only when null or unavailable", async () => {
    render(
      <SummaryTable
        evals={[]}
        rows={[
          buildSummaryRow({
            id: "r3",
            label: "Run 3",
            status: "passed",
            passRate: 100,
            tokens: 1069,
            cost: {
              credits: 0.05,
              basis: "list_rate",
              state: "final",
              reason: null,
            },
          }),
          buildSummaryRow({
            id: "r2",
            label: "Run 2",
            status: "running",
            passRate: null,
            tokens: 0,
            cost: {
              credits: 1,
              basis: "list_rate",
              state: "provisional",
              reason: null,
            },
          }),
          buildSummaryRow({
            id: "r1",
            label: "Run 1",
            status: "cancelled",
            passRate: null,
            tokens: null,
            cost: {
              credits: null,
              basis: "list_rate",
              state: "final",
              reason: "billing_off",
            },
          }),
          buildSummaryRow({
            id: "r0",
            label: "Run 0",
            status: "failed",
            passRate: null,
            tokens: null,
            cost: null,
          }),
        ]}
      />,
    );

    // Without scenario columns: Run(0), Status(1), Scenarios(2), Trials(3), Simulations(4), Pass(5), Duration(6), Tokens(7), Cost(8)
    const run3 = cellsFor("Run 3");
    expect(run3[7]).toHaveTextContent("1,069");
    expect(run3[8]).toHaveTextContent("0.05 credits");

    fireEvent.mouseOver(within(run3[8]).getByText("0.05 credits"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Final · standard rates",
    );

    const run2 = cellsFor("Run 2");
    expect(run2[7]).toHaveTextContent("0");
    expect(run2[8]).toHaveTextContent("1 credit");

    const run1 = cellsFor("Run 1");
    expect(run1[7]).toHaveTextContent("-");
    expect(run1[8]).toHaveTextContent("-");

    const run0 = cellsFor("Run 0");
    expect(run0[7]).toHaveTextContent("-");
    expect(run0[8]).toHaveTextContent("-");
  });
});
