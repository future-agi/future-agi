/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import NodeOutputDetail from "../../AgentBuilder/RunAgentPanel/NodeOutputDetail";
import { useGetNodeExecutionDetail } from "src/api/agent-playground/agent-playground";
import { useNodeTemplateStore } from "../templateStore";
import { registerSummaryRenderer, unregisterRenderer } from "../renderers";
import { ALL_TEMPLATES, CONDITIONAL_TEMPLATE } from "./fixtures";

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeExecutionDetail: vi.fn(),
}));
// Renders each cell through its column's renderer and params.
vi.mock("ag-grid-react", async () => {
  const ReactLib = await import("react");
  const MockAgGrid = ReactLib.forwardRef(function MockAgGrid(props, _ref) {
    return (
      <div data-testid="grid">
        {(props.rowData || []).map((row) => (
          <div key={row.id}>
            {props.columnDefs
              .filter((c) => c.cellRenderer && c.field?.startsWith("output"))
              .map((c) => {
                const Cell = c.cellRenderer;
                return (
                  <Cell
                    key={c.field}
                    value={row[c.field]}
                    data={row}
                    {...(c.cellRendererParams || {})}
                  />
                );
              })}
          </div>
        ))}
      </div>
    );
  });
  return { AgGridReact: MockAgGrid };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/custom-json-viewer/CustomJsonViewer", () => ({
  default: ({ object }) => (
    <div data-testid="json-viewer">{JSON.stringify(object)}</div>
  ),
}));

const detail = (templateName, outputs, inputs = []) =>
  useGetNodeExecutionDetail.mockReturnValue({
    data: {
      node_execution_id: "ne-1",
      node_id: "n1",
      node_template_name: templateName,
      status: "success",
      inputs,
      outputs,
    },
    isLoading: false,
    isError: false,
  });

beforeEach(() => {
  vi.clearAllMocks();
  useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
});
afterEach(() => unregisterRenderer("branch-taken"));

describe("NodeOutputDetail run-output renderers", () => {
  it("renders each port with the renderer the template names", () => {
    // Renderers key on the served port_display_name, not port_key.
    detail("web_fetch", [
      {
        port_id: "p-status",
        port_key: "k1",
        port_display_name: "status",
        payload: { code: 200 },
      },
      {
        port_id: "p-body",
        port_key: "k2",
        port_display_name: "body",
        payload: { ok: true },
      },
    ]);
    render(<NodeOutputDetail executionId="e" nodeExecutionId="ne-1" />);
    // "status" → text renderer (pretty JSON as text); "body" → default json.
    expect(screen.getByText(/"code": 200/)).toBeInTheDocument();
    expect(screen.getByTestId("json-viewer")).toHaveTextContent('{"ok":true}');
  });

  it("uses the renderer in paired mode and the summary renderer", () => {
    registerSummaryRenderer("branch-taken", ({ outputs }) => (
      <div data-testid="summary">{outputs.length} outputs</div>
    ));
    useNodeTemplateStore.setState({
      templates: [
        {
          ...CONDITIONAL_TEMPLATE,
          presentation: {
            ...CONDITIONAL_TEMPLATE.presentation,
            run_output: { ports: { "*": "text" }, summary: "branch-taken" },
          },
        },
      ],
      loaded: true,
    });
    detail(
      "conditional",
      [{ port_id: "x", port_key: "if", payload: { taken: true } }],
      [{ port_id: "i", port_key: "in", payload: "hello" }],
    );
    render(<NodeOutputDetail executionId="e" nodeExecutionId="ne-1" />);
    expect(screen.getByTestId("summary")).toHaveTextContent("1 outputs");
    expect(screen.getByText(/"taken": true/)).toBeInTheDocument();
  });

  it("keeps the default view for nodes without run_output", () => {
    detail("llm_prompt", [
      { port_id: "p", port_key: "response", payload: { a: 1 } },
    ]);
    render(<NodeOutputDetail executionId="e" nodeExecutionId="ne-1" />);
    expect(screen.getByTestId("json-viewer")).toHaveTextContent('{"a":1}');
    expect(screen.queryByTestId("summary")).toBeNull();
  });
});
