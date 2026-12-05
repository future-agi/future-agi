import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import React from "react";
import NodeOutputDetail from "../NodeOutputDetail";
import { useGetNodeExecutionDetail } from "src/api/agent-playground/agent-playground";

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeExecutionDetail: vi.fn(),
}));

vi.mock("ag-grid-react", async () => {
  const React = await import("react");
  const MockAgGrid = React.forwardRef(function MockAgGrid(props, _ref) {
    return (
      <div data-testid="ag-grid-mock">
        {JSON.stringify(props.rowData ?? [])}
      </div>
    );
  });
  return { AgGridReact: MockAgGrid };
});

vi.mock("src/hooks/use-ag-theme", () => ({
  useAgThemeWith: () => ({}),
}));

vi.mock("src/components/custom-json-viewer/CustomJsonViewer", () => ({
  default: () => null,
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src, ...props }) => (
    <span data-testid="svg-color" data-src={src} {...props} />
  ),
}));

describe("NodeOutputDetail - Node execution duration", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useGetNodeExecutionDetail.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
    });
  });

  it("renders 'Select a node to view details' when nodeExecutionId is missing", () => {
    render(<NodeOutputDetail executionId="exec-1" nodeExecutionId={null} />);
    expect(
      screen.getByText("Select a node to view details"),
    ).toBeInTheDocument();
  });

  it("displays formatted duration for a successfully completed node", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "success",
        duration_seconds: 5.2,
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    const durationElement = screen.getByTestId("node-execution-duration");
    expect(durationElement).toBeInTheDocument();
    expect(screen.getByText("5s")).toBeInTheDocument();
  });

  it("distinguishes fast runs from a measured zero and a missing measurement", () => {
    const detail = (
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-1" />
    );
    const measure = (seconds) =>
      useGetNodeExecutionDetail.mockReturnValue({
        data: { status: "success", duration_seconds: seconds },
      });

    measure(null);
    const { rerender } = render(detail);
    expect(
      screen.queryByTestId("node-execution-duration"),
    ).not.toBeInTheDocument();

    for (const [seconds, label] of [
      [0, "0s"],
      [0.001, "<0.1s"],
      [0.099, "<0.1s"],
      [0.1, "0.1s"],
    ]) {
      measure(seconds);
      rerender(React.cloneElement(detail));
      expect(screen.getByTestId("node-execution-duration")).toHaveTextContent(
        label,
      );
    }
  });

  it("displays formatted minutes and seconds for longer executions", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "success",
        duration_seconds: 75,
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.getByTestId("node-execution-duration")).toBeInTheDocument();
    expect(screen.getByText("1m 15s")).toBeInTheDocument();
  });

  it("displays formatted duration for a completed node that errored/failed", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "failed",
        duration_seconds: 12,
        error_message: "Process timed out",
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.getByTestId("node-execution-duration")).toBeInTheDocument();
    expect(screen.getByText("12s")).toBeInTheDocument();
  });

  it("guards against currently running nodes and does not show duration", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "running",
        duration_seconds: 10,
        inputs: [{ payload: "test input" }],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(
      screen.queryByTestId("node-execution-duration"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("10s")).not.toBeInTheDocument();
  });

  it("guards against currently pending nodes and does not show duration", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "pending",
        duration_seconds: 0,
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(
      screen.queryByTestId("node-execution-duration"),
    ).not.toBeInTheDocument();
  });

  it("guards against skipped or unexecuted nodes", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "skipped",
        duration_seconds: null,
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(
      screen.queryByTestId("node-execution-duration"),
    ).not.toBeInTheDocument();
  });

  it("does not show duration if duration_seconds is null or undefined", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "success",
        duration_seconds: null,
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(
      screen.queryByTestId("node-execution-duration"),
    ).not.toBeInTheDocument();
  });

  it("displays error alert alongside partial outputs when a failed node has outputs", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "failed",
        error_message: "Rate limit exceeded on batch 2",
        inputs: [{ portId: "in-1", payload: "prompt 1" }],
        outputs: [{ portId: "out-1", payload: "partial response 1" }],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    const alert = screen.getByTestId("node-error-alert");
    expect(alert).toHaveTextContent("Node execution failed");
    expect(alert).toHaveTextContent("Rate limit exceeded on batch 2");
    expect(screen.getByTestId("ag-grid-mock")).toHaveTextContent(
      "partial response 1",
    );
  });

  it("shows expand toggle on long error messages alongside partial outputs", () => {
    const longError = "Traceback line\n".repeat(20);
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "error",
        error_message: longError,
        inputs: [],
        outputs: [{ portId: "out-1", payload: "partial result" }],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.getByTestId("node-error-alert")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /show full error/i }),
    ).toBeInTheDocument();
  });

  it("keeps showing the skip reason for skipped nodes without marking them as failed", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "skipped",
        error_message: "Skipped because condition branch evaluated to false",
        inputs: [],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.getByTestId("ag-grid-mock")).toHaveTextContent(
      "Skipped because condition branch evaluated to false",
    );
    expect(screen.queryByTestId("node-error-alert")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Node execution failed"),
    ).not.toBeInTheDocument();
  });

  it("keeps displaying error message in the grid when a failed node has no outputs", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "failed",
        error_message: "Connection refused",
        inputs: [{ portId: "in-1", payload: "prompt 1" }],
        outputs: [],
      },
      isLoading: false,
      isError: false,
    });

    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.getByTestId("ag-grid-mock")).toHaveTextContent(
      "Connection refused",
    );
    expect(screen.queryByTestId("node-error-alert")).not.toBeInTheDocument();
  });

  it("does not display error alert for successful or running nodes with stale error_message", () => {
    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "success",
        error_message: "stale error from earlier retry",
        inputs: [],
        outputs: [{ portId: "out-1", payload: "final output" }],
      },
      isLoading: false,
      isError: false,
    });

    const { rerender } = render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.queryByTestId("node-error-alert")).not.toBeInTheDocument();
    expect(screen.getByTestId("ag-grid-mock")).toHaveTextContent(
      "final output",
    );

    useGetNodeExecutionDetail.mockReturnValue({
      data: {
        node_execution_id: "node-exec-1",
        status: "running",
        error_message: "stale error from earlier retry",
        inputs: [],
        outputs: [{ portId: "out-1", payload: "streaming" }],
      },
      isLoading: false,
      isError: false,
    });

    rerender(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );

    expect(screen.queryByTestId("node-error-alert")).not.toBeInTheDocument();
  });
});
