import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import EvalUsageTab from "../EvalUsageTab";

const h = vi.hoisted(() => ({
  logs: {},
}));

vi.mock("../../hooks/useEvalUsage", () => ({
  useEvalUsageChart: () => ({
    data: undefined,
    isLoading: false,
    isFetching: false,
    isError: false,
    refresh: vi.fn(),
  }),
  useEvalUsageLogs: () => h.logs,
}));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("src/sections/projects/DateTimeRangePicker", () => ({
  default: () => null,
}));
vi.mock("../UsageChart", () => ({ default: () => null }));
vi.mock("src/components/data-table", () => {
  const MockDataTable = ({ columns, data, onRowClick }) => {
    const versionCol = columns.find((col) => col.id === "version");
    return (
      <div data-testid="usage-table">
        {data.map((row) => (
          <div key={row.id} data-testid={`usage-row-${row.id}`}>
            <span data-testid={`version-cell-${row.id}`}>
              {versionCol?.cell({
                getValue: () => row.version,
                row: { original: row },
              })}
            </span>
            <button type="button" onClick={() => onRowClick(row)}>
              {`Open ${row.id}`}
            </button>
          </div>
        ))}
      </div>
    );
  };
  MockDataTable.propTypes = {
    columns: PropTypes.array,
    data: PropTypes.array,
    onRowClick: PropTypes.func,
  };
  return { DataTable: MockDataTable, DataTablePagination: () => null };
});
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock(
  "src/sections/evals/EvalDetails/EvalsFeedback/AddEvalsFeedbackDrawer",
  () => ({ default: () => null }),
);
vi.mock("src/sections/evals/EvalDetails/EvalsLog/EvalLogSourceHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/EvalsTasks/PartialInputWarningDetails", () => ({
  default: () => null,
}));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/hooks/use-local-storage", () => ({
  getStorage: () => null,
  setStorage: vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "editor" }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { EDIT_CREATE_DELETE_EVALS: "edit" },
  RolePermission: { EVALS: { edit: { editor: true } } },
}));

describe("EvalUsageTab working copy rendering", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.logs = {
      data: {
        table: [
          {
            row_id: "wc-1",
            score: { cell_value: 1 },
            result: { cell_value: "Passed" },
            input: { cell_value: "draft input" },
            reason: { cell_value: "ok" },
            source: { cell_value: "eval_playground" },
            version: { cell_value: "Working copy" },
            created_at: { cell_value: "2026-12-04T00:00:00Z" },
            status: { cell_value: "success" },
            warnings: { cell_value: [] },
            detail: {
              working_copy: true,
              version_id: null,
              version_number: null,
              output: { output: "Passed", reason: "ok" },
            },
          },
          {
            row_id: "v1-1",
            score: { cell_value: 1 },
            result: { cell_value: "Passed" },
            input: { cell_value: "saved input" },
            reason: { cell_value: "ok" },
            source: { cell_value: "eval_playground" },
            version: { cell_value: "1" },
            created_at: { cell_value: "2026-12-04T00:00:00Z" },
            status: { cell_value: "success" },
            warnings: { cell_value: [] },
            detail: {
              working_copy: false,
              version_id: "ver-1",
              version_number: 1,
              output: { output: "Passed", reason: "ok" },
            },
          },
          {
            row_id: "legacy-1",
            score: { cell_value: 1 },
            result: { cell_value: "Passed" },
            input: { cell_value: "legacy input" },
            reason: { cell_value: "ok" },
            source: { cell_value: "eval_playground" },
            version: { cell_value: null },
            created_at: { cell_value: "2026-12-04T00:00:00Z" },
            status: { cell_value: "success" },
            warnings: { cell_value: [] },
            detail: {
              working_copy: false,
              version_id: null,
              version_number: null,
              output: { output: "Passed", reason: "ok" },
            },
          },
        ],
        pagination: { total: 3, page: 0, page_size: 25 },
      },
      isLoading: false,
      isFetching: false,
      isError: false,
      refresh: vi.fn(),
    };
  });

  it("shows Working copy in both the usage table and detail drawer without a v prefix", async () => {
    render(<EvalUsageTab templateId="tpl-1" />);

    expect(screen.getByTestId("version-cell-wc-1")).toHaveTextContent(
      "Working copy",
    );
    expect(screen.getByTestId("version-cell-v1-1")).toHaveTextContent("v1");
    expect(screen.getByTestId("version-cell-legacy-1")).toHaveTextContent("—");

    await userEvent.click(screen.getByRole("button", { name: "Open wc-1" }));
    expect(screen.getAllByText("Working copy").length).toBeGreaterThanOrEqual(
      2,
    );
    expect(screen.queryByText("vWorking copy")).not.toBeInTheDocument();
  });

  it("names a dataset run's source Dataset in the detail drawer", async () => {
    h.logs.data.table[1].source = { cell_value: "dataset" };
    render(<EvalUsageTab templateId="tpl-1" />);

    await userEvent.click(screen.getByRole("button", { name: "Open v1-1" }));

    expect(screen.getByText("Dataset")).toBeInTheDocument();
    expect(screen.queryByText("dataset")).not.toBeInTheDocument();
  });
});
