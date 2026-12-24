/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import React from "react";
import NodeOutputDetail from "../NodeOutputDetail";
import { IMAGE_URL_RE } from "../../../utils/constants";
import { useGetNodeExecutionDetail } from "src/api/agent-playground/agent-playground";

const { invalidateQueries } = vi.hoisted(() => ({
  invalidateQueries: vi.fn(),
}));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeExecutionDetail: vi.fn(),
}));

vi.mock("@tanstack/react-query", async (importOriginal) => {
  const queryClient = { invalidateQueries };
  return {
    ...(await importOriginal()),
    useQueryClient: () => queryClient,
  };
});

vi.mock("ag-grid-react", async () => {
  const React = await import("react");
  const MockAgGrid = React.forwardRef(function MockAgGrid(props, _ref) {
    const running = !!props.rowData?.some((row) => row._running);
    return (
      <div data-testid="ag-grid-mock" data-running={String(running)}>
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

  it("refetches the node detail every 2s while a live run's step is in progress", () => {
    render(
      <NodeOutputDetail
        executionId="exec-1"
        nodeExecutionId="node-exec-1"
        runStatus="running"
      />,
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
    // A pending step is read again only while its run is live.
    expect(interval("pending")).toBe(2000);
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

describe("NodeOutputDetail - polling follows the run", () => {
  // Options passed to the detail query on the latest render
  const queryOptions = () =>
    useGetNodeExecutionDetail.mock.calls.at(-1)?.[2] ?? {};
  // Query state as react-query hands it to refetchInterval (raw response)
  const stepQuery = (status) => ({
    state: { data: { data: { result: { status } } } },
  });
  const showStep = (data) =>
    useGetNodeExecutionDetail.mockReturnValue({
      data,
      isLoading: false,
      isError: false,
    });
  const gridRunning = () =>
    screen.getByTestId("ag-grid-mock").getAttribute("data-running");

  beforeEach(() => {
    vi.clearAllMocks();
  });

  // A run with no status (undefined, or null from the API) is settled too:
  // isInProgress counts only pending and running (NodeOutputDetail.jsx:229,
  // :232-235), so isRunLive is false (:262), refetchInterval is false (:273)
  // and no grid row is marked running (:326).
  it.each([
    "success",
    "failed",
    "error",
    "cancelled",
    "SUCCESS",
    undefined,
    null,
  ])("does not poll a RUNNING step row once the run is %s", (runStatus) => {
    showStep({ status: "running", inputs: [], outputs: [] });

    render(
      <NodeOutputDetail
        executionId="exec-1"
        nodeExecutionId="node-exec-1"
        runStatus={runStatus}
      />,
    );

    expect(queryOptions().refetchInterval).toBe(false);
    expect(gridRunning()).toBe("false");
  });

  it.each(["running", "pending", "PENDING"])(
    "polls the selected step while the run is %s",
    (runStatus) => {
      showStep({ status: "running", inputs: [], outputs: [] });

      render(
        <NodeOutputDetail
          executionId="exec-1"
          nodeExecutionId="node-exec-1"
          runStatus={runStatus}
        />,
      );

      const { refetchInterval } = queryOptions();
      expect(typeof refetchInterval).toBe("function");
      expect(refetchInterval(stepQuery("running"))).toBe(2000);
      expect(refetchInterval(stepQuery("PENDING"))).toBe(2000);
      expect(refetchInterval(stepQuery("success"))).toBe(false);
      expect(refetchInterval(stepQuery("skipped"))).toBe(false);
      expect(gridRunning()).toBe("true");
    },
  );

  it("refreshes a pending sub-agent step until it settles", () => {
    const subAgentStep = () => (
      <NodeOutputDetail
        executionId="sub-exec-1"
        nodeExecutionId="inner-exec-1"
        runStatus="running"
      />
    );
    showStep({ status: "pending", inputs: [], outputs: [] });
    const { rerender } = render(subAgentStep());

    expect(useGetNodeExecutionDetail).toHaveBeenLastCalledWith(
      "sub-exec-1",
      "inner-exec-1",
      expect.anything(),
    );
    expect(queryOptions().refetchInterval(stepQuery("pending"))).toBe(2000);
    expect(gridRunning()).toBe("true");

    showStep({
      status: "success",
      duration_seconds: 3,
      inputs: [{ payload: "hi" }],
      outputs: [{ payload: "done" }],
    });
    rerender(subAgentStep());

    expect(gridRunning()).toBe("false");
    expect(screen.getByText("3s")).toBeInTheDocument();
    expect(queryOptions().refetchInterval(stepQuery("success"))).toBe(false);
  });

  it("refreshes every cached step detail once when the run finishes", () => {
    showStep({ status: "running", inputs: [], outputs: [] });
    const step = (runStatus) => (
      <NodeOutputDetail
        executionId="sub-exec-1"
        nodeExecutionId="inner-exec-1"
        runStatus={runStatus}
      />
    );

    const { rerender } = render(step("running"));
    expect(invalidateQueries).not.toHaveBeenCalled();

    rerender(step("success"));
    // Prefix key: covers sub-agent steps that are cached but not shown;
    // the predicate leaves out a step whose read was refused
    expect(invalidateQueries).toHaveBeenCalledTimes(1);
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "node-execution-detail"],
      predicate: expect.any(Function),
    });
    expect(gridRunning()).toBe("false");

    rerender(step("success"));
    expect(invalidateQueries).toHaveBeenCalledTimes(1);
  });

  it("treats a step row without a status as settled", () => {
    showStep({ inputs: [], outputs: [] });

    render(
      <NodeOutputDetail
        executionId="exec-1"
        nodeExecutionId="node-exec-1"
        runStatus="running"
      />,
    );

    expect(queryOptions().refetchInterval(stepQuery(undefined))).toBe(false);
    expect(gridRunning()).toBe("false");
  });
});

describe("NodeOutputDetail - partial output errors and skipped nodes", () => {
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
      <NodeOutputDetail
        executionId="exec-1"
        nodeExecutionId="node-exec-1"
        runStatus="success"
      />,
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
      <NodeOutputDetail
        executionId="exec-1"
        nodeExecutionId="node-exec-1"
        runStatus="running"
      />,
    );

    expect(screen.queryByTestId("node-error-alert")).not.toBeInTheDocument();
  });
});

describe("IMAGE_URL_RE (NodeOutputDetail)", () => {
  it("matches PNG URLs", () => {
    expect(IMAGE_URL_RE.test("https://example.com/image.png")).toBe(true);
  });

  it("matches JPEG URLs", () => {
    expect(IMAGE_URL_RE.test("https://example.com/photo.jpg")).toBe(true);
    expect(IMAGE_URL_RE.test("https://example.com/photo.jpeg")).toBe(true);
  });

  it("matches WebP URLs", () => {
    expect(IMAGE_URL_RE.test("https://example.com/image.webp")).toBe(true);
  });

  it("matches GIF URLs", () => {
    expect(IMAGE_URL_RE.test("https://example.com/anim.gif")).toBe(true);
  });

  it("matches URLs with query strings", () => {
    expect(
      IMAGE_URL_RE.test("https://cdn.example.com/img.png?v=123&w=800"),
    ).toBe(true);
  });

  it("is case-insensitive", () => {
    expect(IMAGE_URL_RE.test("https://example.com/IMAGE.PNG")).toBe(true);
    expect(IMAGE_URL_RE.test("https://example.com/photo.JPEG")).toBe(true);
  });

  it("does not match plain text", () => {
    expect(IMAGE_URL_RE.test("hello world")).toBe(false);
  });

  it("does not match non-image URLs", () => {
    expect(IMAGE_URL_RE.test("https://example.com/file.pdf")).toBe(false);
    expect(IMAGE_URL_RE.test("https://example.com/data.json")).toBe(false);
  });

  it("matches one link only, commas in its path included", () => {
    expect(
      IMAGE_URL_RE.test("https://cdn.example.com/w_200,h_100/photo.jpg"),
    ).toBe(true);
    expect(
      IMAGE_URL_RE.test("https://a.example/1.png, https://a.example/2.png"),
    ).toBe(false);
  });

  it("does not match http-less strings", () => {
    expect(IMAGE_URL_RE.test("/local/path/image.png")).toBe(false);
  });
});
