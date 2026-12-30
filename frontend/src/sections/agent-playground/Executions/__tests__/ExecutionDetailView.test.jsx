import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ExecutionDetailView from "../ExecutionDetailView";
import {
  useGetExecutionDetail,
  useGetNodeTemplates,
} from "src/api/agent-playground/agent-playground";

const { detailProps, invalidateQueries } = vi.hoisted(() => ({
  detailProps: vi.fn(),
  invalidateQueries: vi.fn(),
}));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetExecutionDetail: vi.fn(),
  useGetNodeTemplates: vi.fn(),
}));

vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries }),
}));

// Records the props it is given and shows which step it would read.
vi.mock("../../AgentBuilder/RunAgentPanel/NodeOutputDetail", () => ({
  default: (props) => {
    detailProps(props);
    return <output>{`${props.executionId}/${props.nodeExecutionId}`}</output>;
  },
}));

vi.mock("src/components/AgentGraph", () => ({
  AgentGraph: () => <div data-testid="agent-graph" />,
}));

vi.mock("src/components/AgentGraph/layoutUtils", () => ({
  START_ID: "__start__",
  END_ID: "__end__",
}));

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="svg-color" data-src={src} />,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span />,
}));

const execution = (status, subStatus) => ({
  status,
  nodes: [
    {
      id: "agent",
      node_execution: { id: "agent-exec", status: "running" },
      sub_graph: {
        id: "sub-exec",
        status: subStatus,
        nodes: [
          {
            id: "inner",
            node_execution: { id: "inner-exec", status: "running" },
          },
        ],
      },
    },
  ],
});

describe("ExecutionDetailView - node detail wiring", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("loads the node templates the step detail renders with, without relying on the graph", () => {
    useGetExecutionDetail.mockReturnValue({
      data: execution("success"),
      isLoading: false,
      isError: false,
    });

    render(<ExecutionDetailView graphId="graph-1" executionId="root-exec" />);

    expect(useGetNodeTemplates).toHaveBeenCalled();
  });

  it.each(["running", "success"])(
    "passes the %s run status with the selected sub-agent step",
    (status) => {
      useGetExecutionDetail.mockReturnValue({
        data: execution(status),
        isLoading: false,
        isError: false,
      });

      render(<ExecutionDetailView graphId="graph-1" executionId="root-exec" />);

      expect(detailProps.mock.calls.at(-1)[0]).toMatchObject({
        executionId: "sub-exec",
        nodeExecutionId: "inner-exec",
        runStatus: status,
      });
    },
  );

  it("passes a failed sub-agent's own status with its step while the run goes on", () => {
    useGetExecutionDetail.mockReturnValue({
      data: execution("running", "failed"),
      isLoading: false,
      isError: false,
    });

    render(<ExecutionDetailView graphId="graph-1" executionId="root-exec" />);

    expect(detailProps.mock.calls.at(-1)[0]).toMatchObject({
      executionId: "sub-exec",
      nodeExecutionId: "inner-exec",
      runStatus: "failed",
    });
  });
});

// Shape of GET execution detail: nodes carry node_execution (brief) and
// subgraph nodes carry the child run as sub_graph.
const nodeExecution = (id, start, end) => ({
  id,
  status: "success",
  started_at: `2026-12-01T${start}Z`,
  completed_at: `2026-12-01T${end}Z`,
  error_message: null,
});

const subAgentRun = {
  id: "exec-root",
  status: "success",
  input_payload: {},
  output_payload: {},
  started_at: "2026-12-01T10:00:00Z",
  completed_at: "2026-12-01T10:00:06Z",
  error_message: null,
  nodes: [
    {
      id: "n-plan",
      type: "atomic",
      name: "Planner",
      node_execution: nodeExecution("ne-plan", "10:00:00", "10:00:01.500"),
      sub_graph: null,
    },
    {
      id: "n-research",
      type: "subgraph",
      name: "Research agent",
      node_execution: nodeExecution("ne-research", "10:00:02", "10:00:05"),
      sub_graph: {
        id: "exec-child",
        status: "success",
        started_at: "2026-12-01T10:00:02Z",
        completed_at: "2026-12-01T10:00:05Z",
        nodes: [
          {
            id: "n-search",
            type: "atomic",
            name: "Searcher",
            node_execution: nodeExecution(
              "ne-search",
              "10:00:02",
              "10:00:04.250",
            ),
            sub_graph: null,
          },
          {
            id: "n-sum",
            type: "atomic",
            name: "Summariser",
            node_execution: nodeExecution("ne-sum", "10:00:04.250", "10:00:05"),
            sub_graph: null,
          },
        ],
        node_connections: [],
      },
    },
    {
      id: "n-skipped",
      type: "atomic",
      name: "Fallback",
      node_execution: null,
      sub_graph: null,
    },
  ],
  node_connections: [],
};

describe("ExecutionDetailView run failure", () => {
  const show = (data) => {
    useGetExecutionDetail.mockReturnValue({
      data,
      isLoading: false,
      isError: false,
    });
    render(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
  };
  const reason = "Missing required input: 'w4qa5_audience'";

  it("says why a run failed before any step ran", () => {
    const nodes = subAgentRun.nodes.map((node) => ({
      ...node,
      node_execution: { id: `ne-${node.id}`, status: "skipped" },
      sub_graph: null,
    }));
    show({ ...subAgentRun, status: "failed", error_message: reason, nodes });
    expect(screen.getByRole("alert")).toHaveTextContent(`Run failed${reason}`);
    expect(screen.getByTestId("agent-graph")).toBeInTheDocument();
  });

  const generic = "One or more nodes failed";
  const step = (id, status, message, subGraph = null) => ({
    id,
    type: subGraph ? "subgraph" : "atomic",
    name: id,
    node_execution: { id: `ne-${id}`, status, error_message: message },
    sub_graph: subGraph,
  });
  const failedRun = (nodes, message = generic) => ({
    ...subAgentRun,
    status: "FAILED",
    error_message: message,
    nodes,
  });

  it.each([generic, ` ${generic.toUpperCase()} `, null])(
    "shows a skipped step's reason when the run only says %j",
    (message) => {
      show(failedRun([step("topic", "SKIPPED", reason)], message));
      expect(screen.getByRole("alert").textContent).toBe(`Run failed${reason}`);
    },
  );

  it("shows the run's own reason when it has no steps", () => {
    show(failedRun([], reason));
    expect(screen.getByRole("alert").textContent).toBe(`Run failed${reason}`);
  });

  it("keeps the run's own specific reason over its steps' reasons", () => {
    show(failedRun([step("a", "FAILED", "Other")], reason));
    expect(screen.getByRole("alert").textContent).toBe(`Run failed${reason}`);
  });

  it("falls back to the generic message when no step gives a reason", () => {
    show(failedRun([step("a", "SKIPPED", null), step("b", "FAILED", " ")]));
    expect(screen.getByRole("alert").textContent).toBe(`Run failed${generic}`);
  });

  it("lists each distinct reason once, without steps skipped as a consequence", () => {
    show(
      failedRun([
        step("a", "FAILED", "Model timed out"),
        step("b", "SKIPPED", reason),
        step("c", "SKIPPED", reason),
        step(
          "d",
          "SKIPPED",
          "Upstream node 1f0c is FAILED, port 'x' has no default value",
        ),
        step("e", "SKIPPED", "Branch not taken"),
        step("f", "SUCCESS", "Not a failure"),
      ]),
    );
    expect(screen.getByRole("alert").textContent).toBe(
      `Run failedModel timed out; ${reason}`,
    );
  });

  it("shows the reason from inside a failed sub-agent", () => {
    const inner = {
      ...failedRun([step("inner", "SKIPPED", reason)]),
      id: "exec-child",
    };
    const message = "Child graph execution failed: FAILED";
    show(failedRun([step("sub", "FAILED", message, inner)]));
    expect(screen.getByRole("alert").textContent).toBe(`Run failed${reason}`);
  });

  it("shows no failure on a successful run whose step was skipped", () => {
    show({
      ...failedRun([step("topic", "SKIPPED", reason)], null),
      status: "SUCCESS",
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows no failure on a run that did not fail or gave no reason", () => {
    show({ ...subAgentRun, error_message: reason });
    show({ ...subAgentRun, status: "failed" });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("ExecutionDetailView node output list", () => {
  beforeEach(() => {
    // One stable object, as react-query returns between renders.
    useGetExecutionDetail.mockReturnValue({
      data: subAgentRun,
      isLoading: false,
      isError: false,
    });
  });

  it("lists executed nodes and sub-agent nodes and drives the detail panel", () => {
    render(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);

    const names = ["Planner", "Research agent", "Searcher", "Summariser"];
    for (const name of names) {
      expect(screen.getByText(name)).toBeInTheDocument();
    }
    expect(screen.queryByText("Fallback")).not.toBeInTheDocument();

    expect(screen.getByText("1.50s")).toBeInTheDocument();
    expect(screen.getByText("3.00s")).toBeInTheDocument();
    expect(screen.getByText("2.25s")).toBeInTheDocument();
    expect(screen.getByText("750ms")).toBeInTheDocument();
    expect(screen.queryByText("0.0000")).not.toBeInTheDocument();

    expect(screen.getByRole("status")).toHaveTextContent("exec-child/ne-sum");

    fireEvent.click(screen.getByText("Planner"));
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");

    fireEvent.click(screen.getByText("Searcher"));
    expect(screen.getByRole("status")).toHaveTextContent(
      "exec-child/ne-search",
    );

    fireEvent.click(screen.getByText("Research agent"));
    expect(screen.getByRole("status")).toHaveTextContent(
      "exec-root/ne-research",
    );
  });

  it("keeps the clicked node across polls while it is still in the run", () => {
    const view = (
      <ExecutionDetailView graphId="graph-1" executionId="exec-root" />
    );
    const { rerender } = render(view);
    fireEvent.click(screen.getByText("Planner"));
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");

    // A poll returns a new data object with the same nodes.
    useGetExecutionDetail.mockReturnValue({
      data: { ...subAgentRun, nodes: [...subAgentRun.nodes] },
      isLoading: false,
      isError: false,
    });
    // A fresh element, so React re-renders the view and reads the new data.
    rerender(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");

    // Once the clicked node is gone, auto-select picks the last executed node.
    useGetExecutionDetail.mockReturnValue({
      data: { ...subAgentRun, nodes: subAgentRun.nodes.slice(1) },
      isLoading: false,
      isError: false,
    });
    rerender(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
    expect(screen.getByRole("status")).toHaveTextContent("exec-child/ne-sum");
  });

  it("follows the latest executed node across polls until the user picks one", () => {
    // First poll: only the planner has run, so it is auto-selected.
    const [plan, research, skipped] = subAgentRun.nodes;
    useGetExecutionDetail.mockReturnValue({
      data: {
        ...subAgentRun,
        status: "running",
        nodes: [plan, { ...research, node_execution: null }, skipped],
      },
      isLoading: false,
      isError: false,
    });
    const { rerender } = render(
      <ExecutionDetailView graphId="graph-1" executionId="exec-root" />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");

    // Next poll: the planner is still there and the sub-agent has run.
    useGetExecutionDetail.mockReturnValue({
      data: { ...subAgentRun, nodes: [...subAgentRun.nodes] },
      isLoading: false,
      isError: false,
    });
    rerender(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
    expect(screen.getByRole("status")).toHaveTextContent("exec-child/ne-sum");
  });

  it("auto-selects the step that started last, two sub-agent levels down", () => {
    // API order is graph order: the last top-level node started earlier
    // than a step inside a nested sub-agent.
    const atomic = (id, name, exec) => ({
      id,
      type: "atomic",
      name,
      node_execution: exec,
      sub_graph: null,
    });
    useGetExecutionDetail.mockReturnValue({
      data: {
        ...subAgentRun,
        nodes: [
          {
            id: "n-outer",
            type: "subgraph",
            name: "Outer agent",
            node_execution: nodeExecution("ne-outer", "10:00:00", "10:00:09"),
            sub_graph: {
              id: "exec-mid",
              nodes: [
                {
                  id: "n-inner",
                  type: "subgraph",
                  name: "Inner agent",
                  node_execution: nodeExecution(
                    "ne-inner",
                    "10:00:01",
                    "10:00:09",
                  ),
                  sub_graph: {
                    id: "exec-deep",
                    nodes: [
                      atomic(
                        "n-late",
                        "Late step",
                        nodeExecution("ne-late", "10:00:08", "10:00:09"),
                      ),
                    ],
                  },
                },
                atomic(
                  "n-mid",
                  "Mid step",
                  nodeExecution("ne-mid", "10:00:02", "10:00:03"),
                ),
              ],
            },
          },
          atomic(
            "n-last",
            "Last in order",
            nodeExecution("ne-last", "10:00:04", "10:00:05"),
          ),
        ],
      },
      isLoading: false,
      isError: false,
    });
    render(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
    expect(screen.getByText("Late step")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("exec-deep/ne-late");
  });

  it("does not list or auto-select pending and skipped steps", () => {
    const [plan, research] = subAgentRun.nodes;
    const record = (id, status) => ({
      id,
      status,
      started_at: null,
      completed_at: null,
      error_message: null,
    });
    useGetExecutionDetail.mockReturnValue({
      data: {
        ...subAgentRun,
        status: "running",
        nodes: [
          plan,
          {
            ...research,
            node_execution: record("ne-research", "pending"),
            sub_graph: null,
          },
          {
            id: "n-fallback",
            type: "atomic",
            name: "Fallback",
            node_execution: record("ne-fallback", "skipped"),
            sub_graph: null,
          },
        ],
      },
      isLoading: false,
      isError: false,
    });
    render(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
    expect(screen.getByText("Planner")).toBeInTheDocument();
    expect(screen.queryByText("Research agent")).not.toBeInTheDocument();
    expect(screen.queryByText("Fallback")).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");
  });

  it("drops a picked step back to auto-select once its record disappears", () => {
    const { rerender } = render(
      <ExecutionDetailView graphId="graph-1" executionId="exec-root" />,
    );
    fireEvent.click(screen.getByText("Planner"));
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");

    // A poll keeps the planner node but without its execution record.
    const [plan, ...rest] = subAgentRun.nodes;
    const nodes = [{ ...plan, node_execution: null }, ...rest];
    useGetExecutionDetail.mockReturnValue({
      data: { ...subAgentRun, nodes },
      isLoading: false,
      isError: false,
    });
    rerender(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);
    expect(screen.getByRole("status")).toHaveTextContent("exec-child/ne-sum");
  });

  it("refreshes a settled step's detail unless its read was refused", () => {
    invalidateQueries.mockClear();
    render(<ExecutionDetailView graphId="graph-1" executionId="exec-root" />);

    // The planner's record is "success", a terminal status, so its detail is
    // marked stale (ExecutionDetailView.jsx:72-88) through a filter whose
    // predicate leaves out a refused read (:86; isNotRefusedQuery and
    // isRefusedRead, utils/workflowExecution.js:36-43).
    const refresh = invalidateQueries.mock.calls
      .map(([filters]) => filters)
      .find(({ queryKey }) => queryKey.includes("ne-plan"));
    expect(refresh.queryKey).toEqual([
      "agent-playground",
      "node-execution-detail",
      "exec-root",
      "ne-plan",
    ]);
    // Query state as react-query hands it to the predicate.
    const lastRead = (error) => ({ state: { error } });
    expect(refresh.predicate(lastRead({ statusCode: 403 }))).toBe(false);
    expect(refresh.predicate(lastRead({ response: { status: 404 } }))).toBe(
      false,
    );
    expect(refresh.predicate(lastRead({ statusCode: 503 }))).toBe(true);
    expect(refresh.predicate(lastRead(null))).toBe(true);
  });
});
