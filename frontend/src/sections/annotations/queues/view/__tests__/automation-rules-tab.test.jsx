import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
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
