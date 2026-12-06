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
  const MockAgGrid = React.forwardRef(function MockAgGrid(_props, _ref) {
    return <div data-testid="ag-grid-mock" />;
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

  it("refetches the node detail every 2s only while the node is running", () => {
    render(
      <NodeOutputDetail executionId="exec-1" nodeExecutionId="node-exec-1" />,
    );
    const [executionId, nodeExecutionId, options] =
      useGetNodeExecutionDetail.mock.calls[0];
    expect([executionId, nodeExecutionId]).toEqual(["exec-1", "node-exec-1"]);
    const interval = (status) => {
      const result = { status };
      return options.refetchInterval({ state: { data: { data: { result } } } });
    };
    expect(interval("running")).toBe(2000);
    expect(interval("RUNNING")).toBe(2000);
    expect(interval("pending")).toBeFalsy();
    expect(interval("success")).toBeFalsy();
    expect(options.refetchInterval({ state: {} })).toBeFalsy();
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
});
