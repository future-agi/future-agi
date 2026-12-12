import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AutomationRulesTab from "../automation-rules-tab";

const { useRules } = vi.hoisted(() => ({ useRules: vi.fn() }));
function MockAgGridReact({ rowData, columnDefs, context }) {
  return (
    <div>
      {columnDefs.map((column) => (
        <section key={column.field} aria-label={column.headerName || column.field}>
          <h2>{column.headerName}</h2>
          {rowData.map((row) => {
            const Cell = column.cellRenderer;
            return Cell ? <Cell key={row.id} data={row} context={context} /> : null;
          })}
        </section>
      ))}
    </div>
  );
}

MockAgGridReact.propTypes = {
  rowData: PropTypes.array.isRequired,
  columnDefs: PropTypes.array.isRequired,
  context: PropTypes.object,
};

vi.mock("ag-grid-react", () => ({ AgGridReact: MockAgGridReact }));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-dialog", () => ({ ConfirmDialog: () => null }));
vi.mock("../create-rule-dialog", () => ({ default: () => null }));
vi.mock("../edit-rule-dialog", () => ({ default: () => null }));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAutomationRules: useRules,
  useUpdateAutomationRule: () => ({ mutate: vi.fn() }),
  useDeleteAutomationRule: () => ({ mutate: vi.fn() }),
  useEvaluateRule: () => ({ mutate: vi.fn(), isPending: false }),
}));

function showRule(fields) {
  useRules.mockReturnValue({
    data: { results: [{ id: "rule", name: "Route failures", enabled: true, ...fields }] },
    isLoading: false,
    hasNextPage: false,
  });
  render(<AutomationRulesTab queueId="queue" queue={{ id: "queue" }} />);
}

describe("automation routed item count", () => {
  it("shows successful routed items rather than the execution count", () => {
    showRule({ trigger_count: 7, routed_count: 42 });
    expect(screen.getByRole("region", { name: "Items routed" })).toHaveTextContent("42");
  });

  it("never presents legacy executions as routed items", () => {
    showRule({ trigger_count: 7 });
    const count = screen.getByRole("region", { name: "Items routed" });
    expect(count).toHaveTextContent("0");
    expect(count).not.toHaveTextContent("7");
  });
});
