/* eslint-disable react/prop-types */
// The "columns" run-output layout (eval step): one row, a column per input
// value and per evaluator, each cell through its port renderer.
import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { render, screen, within } from "src/utils/test-utils";
import NodeOutputDetail from "../NodeOutputDetail";
import { useGetNodeExecutionDetail } from "src/api/agent-playground/agent-playground";

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeExecutionDetail: vi.fn(),
}));

vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

const EVAL_RUN_OUTPUT = {
  layout: "columns",
  ports: { "*": "eval-result", passthrough: "hidden" },
  summary: null,
};
vi.mock("../../../nodeKit/useRunOutputSpec", () => ({
  default: (name) => (name === "eval" ? EVAL_RUN_OUTPUT : null),
}));

// Renders each column's header and its cell for every row.
vi.mock("ag-grid-react", async () => {
  const React = await import("react");
  const MockAgGrid = React.forwardRef(function MockAgGrid(props, _ref) {
    return (
      <table data-testid="ag-grid-mock">
        <thead>
          <tr>
            {props.columnDefs.map((col) => (
              <th key={col.field}>{col.headerName}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {props.rowData.map((row) => (
            <tr key={row.id}>
              {props.columnDefs.map((col) => {
                const Cell = col.cellRenderer;
                return (
                  <td key={col.field} data-testid={`cell-${col.headerName}`}>
                    <Cell
                      value={row[col.field]}
                      data={row}
                      {...col.cellRendererParams}
                    />
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    );
  });
  return { AgGridReact: MockAgGrid };
});

vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/custom-json-viewer/CustomJsonViewer", () => ({
  default: () => null,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

const port = (name, payload) => ({ port_display_name: name, payload });
const detail = (overrides) => ({
  data: {
    node_execution_id: "ne-1",
    node_template_name: "eval",
    status: "success",
    duration_seconds: 1.2,
    inputs: [port("Answer.response", "Paris is the capital of France.")],
    outputs: [
      port(
        "toxicity",
        JSON.stringify({ output: true, reason: "Neutral.", passed: true }),
      ),
      port("qa_accuracy", { output: 0.45, reason: "Partly.", passed: false }),
      port("passthrough", { "Answer.response": "Paris" }),
    ],
    ...overrides,
  },
  isLoading: false,
  isError: false,
});

const renderDetail = () =>
  render(<NodeOutputDetail executionId="exec-1" nodeExecutionId="ne-1" />);

describe("NodeOutputDetail - columns layout", () => {
  beforeEach(() => {
    useGetNodeExecutionDetail.mockReturnValue(detail());
  });

  it("puts the evaluated value and one column per evaluator in one row", () => {
    renderDetail();
    const headers = screen
      .getAllByRole("columnheader")
      .map((th) => th.textContent);
    expect(headers).toEqual(["Answer.response", "toxicity", "qa_accuracy"]);
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getByTestId("cell-Answer.response")).toHaveTextContent(
      "Paris is the capital of France.",
    );
  });

  it("shows pass/fail and scores coloured by the served verdict", () => {
    renderDetail();
    const toxicity = within(screen.getByTestId("cell-toxicity")).getByTestId(
      "eval-result",
    );
    expect(toxicity).toHaveTextContent("Pass");
    expect(toxicity).toHaveAttribute("data-passed", "true");

    const qa = within(screen.getByTestId("cell-qa_accuracy")).getByTestId(
      "eval-result",
    );
    expect(qa).toHaveTextContent("45%");
    expect(qa).toHaveAttribute("data-passed", "false");
  });

  it("drops the Show inputs switch, since the inputs are always shown", () => {
    renderDetail();
    expect(screen.queryByText("Show inputs")).not.toBeInTheDocument();
  });

  it("keeps the error row when the step failed without outputs", () => {
    useGetNodeExecutionDetail.mockReturnValue(
      detail({
        status: "failed",
        error_message: "Eval template not found",
        outputs: [],
      }),
    );
    renderDetail();
    expect(screen.getByText("Eval template not found")).toBeInTheDocument();
    expect(screen.queryByTestId("eval-result")).not.toBeInTheDocument();
    expect(screen.getByText("Show inputs")).toBeInTheDocument();
  });
});
