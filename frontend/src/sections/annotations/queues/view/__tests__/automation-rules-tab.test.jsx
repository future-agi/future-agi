import { describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { act, render, screen } from "src/utils/test-utils";
import {
  rememberRuleRun,
  ruleRunProblem,
} from "src/api/annotation-queues/rule-run-problem";
import { fDateTime } from "src/utils/format-time";
import AutomationRulesTab from "../automation-rules-tab";

const mocks = vi.hoisted(() => ({
  grid: null,
  rule: {
    id: "rule-1",
    name: "Nightly rows",
    source_type: "dataset_row",
    trigger_frequency: "manual",
    trigger_count: 0,
    last_triggered_at: null,
    enabled: true,
  },
}));

vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function MockGrid(props, _ref) {
      mocks.grid = props;
      return null;
    }),
  };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("../create-rule-dialog", () => ({ default: () => null }));
vi.mock("../edit-rule-dialog", () => ({ default: () => null }));
vi.mock(
  "src/api/annotation-queues/annotation-queues",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useAutomationRules: () => ({
      data: { results: [mocks.rule] },
      isLoading: false,
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
      isError: false,
      isFetchNextPageError: false,
      refetch: vi.fn(),
    }),
    useUpdateAutomationRule: () => ({ mutate: vi.fn() }),
    useDeleteAutomationRule: () => ({ mutate: vi.fn() }),
    useEvaluateRule: () => ({ mutate: vi.fn(), isPending: false }),
  }),
);

const actionsColumn = () =>
  mocks.grid.columnDefs.find((column) => column.field === "actions");

describe("AutomationRulesTab Run Now", () => {
  it("gives the actions cell the rule's enabled value, so switching a rule redraws Run Now", () => {
    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);

    // Rows update in place, and the grid redraws a cell only when its value
    // changes; without a value that follows enabled, Run Now keeps its old state.
    const { valueGetter } = actionsColumn();
    expect(valueGetter({ data: { ...mocks.rule, enabled: true } })).toBe(true);
    expect(valueGetter({ data: { ...mocks.rule, enabled: false } })).toBe(
      false,
    );
  });

  it("disables Run Now for a switched-off rule and enables it again when switched on", () => {
    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);
    const { cellRenderer: Actions } = actionsColumn();
    const context = mocks.grid.context;

    const { rerender } = render(
      <Actions data={{ ...mocks.rule, enabled: false }} context={context} />,
    );
    expect(screen.getByRole("button", { name: "Run Now" })).toBeDisabled();

    rerender(
      <Actions data={{ ...mocks.rule, enabled: true }} context={context} />,
    );
    expect(screen.getByRole("button", { name: "Run Now" })).toBeEnabled();
  });
});

describe("AutomationRulesTab Last Triggered", () => {
  // The server writes last_triggered_at when a run completes, so a rule whose
  // only runs failed answers null like one that never ran.
  it("says that no run completed, not that none started", () => {
    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);
    const { cellRenderer: LastTriggered } = mocks.grid.columnDefs.find(
      (column) => column.field === "last_triggered_at",
    );

    const { rerender } = render(<LastTriggered data={mocks.rule} />);
    expect(screen.getByText("No completed run yet")).toBeInTheDocument();
    expect(screen.queryByText("Never")).toBeNull();

    const at = "2026-12-24T10:15:00Z";
    rerender(<LastTriggered data={{ ...mocks.rule, last_triggered_at: at }} />);
    expect(screen.getByText(fDateTime(at))).toBeInTheDocument();
  });

  it("marks a rule whose last Run Now here could not deliver", async () => {
    render(<AutomationRulesTab queueId="queue-1" queue={{ id: "queue-1" }} />);
    const { cellRenderer: LastTriggered } = mocks.grid.columnDefs.find(
      (column) => column.field === "last_triggered_at",
    );
    const queryClient = new QueryClient();
    const rule = {
      ...mocks.rule,
      destination: "webhook",
      last_triggered_at: "2026-12-24T10:15:00Z",
    };
    render(<LastTriggered data={rule} />, { queryClient });
    expect(screen.queryByRole("img")).toBeNull();

    act(() => {
      rememberRuleRun(
        queryClient,
        rule.id,
        ruleRunProblem(
          { matched: 60, sampled: 60, added: 0, failed: 2, deferred: 58 },
          rule,
        ),
      );
    });
    expect(
      await screen.findByRole("img", {
        name: "Run Now: 2 deliveries failed, 58 waiting",
      }),
    ).toBeInTheDocument();
  });
});
