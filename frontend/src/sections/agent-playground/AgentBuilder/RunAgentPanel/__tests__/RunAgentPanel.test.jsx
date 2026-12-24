/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { fireEvent, render, screen } from "src/utils/test-utils";
import RunAgentPanel from "../RunAgentPanel";

const { detailProps, runState } = vi.hoisted(() => ({
  detailProps: vi.fn(),
  runState: { isRunning: false },
}));

// Records the props it is given and shows which step it would read.
vi.mock("../NodeOutputDetail", () => ({
  default: (props) => {
    detailProps(props);
    return <output>{`${props.executionId}/${props.nodeExecutionId}`}</output>;
  },
}));

vi.mock("src/components/AgentGraph", () => ({
  AgentGraph: ({ onNodeClick }) => (
    <button
      type="button"
      onClick={(event) => onNodeClick(event, { id: "agent__inner" })}
    >
      inner step
    </button>
  ),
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

vi.mock("../../../components/PanelErrorBoundary", () => ({
  default: ({ children }) => children,
}));

vi.mock("../../../store", () => ({
  useWorkflowRunStoreShallow: (selector) => selector(runState),
  useAgentPlaygroundStoreShallow: (selector) =>
    selector({ currentAgent: { name: "Support bot" } }),
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="svg-color" data-src={src} />,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span />,
}));

// The execution detail endpoint's own shape: snake_case `node_execution` and
// `sub_graph`, passed through by the query unchanged.
const execution = (status, innerStatus, subStatus) => ({
  status,
  nodes: [
    { id: "first", node_execution: { id: "first-exec", status: "success" } },
    {
      id: "agent",
      node_execution: { id: "agent-exec", status: "running" },
      sub_graph: {
        id: "sub-exec",
        status: subStatus,
        nodes: [
          {
            id: "inner",
            node_execution: { id: "inner-exec", status: innerStatus },
          },
        ],
      },
    },
  ],
});

const lastDetailProps = () => detailProps.mock.calls.at(-1)[0];

const renderPanel = (executionData, props = {}) =>
  render(
    <RunAgentPanel
      panelHeight={300}
      onResize={vi.fn()}
      executionId="root-exec"
      executionData={executionData}
      {...props}
    />,
  );

describe("RunAgentPanel - node detail wiring", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    runState.isRunning = false;
  });

  it("titles the step list with the agent's name", () => {
    renderPanel(execution("success", "success", "success"));

    expect(screen.getByText("Support bot Logs")).toBeInTheDocument();
  });

  it("auto-selects the first executed step while running", () => {
    runState.isRunning = true;
    renderPanel(execution("running", "pending"));

    expect(lastDetailProps()).toMatchObject({
      executionId: "root-exec",
      nodeExecutionId: "first-exec",
      runStatus: "running",
    });
  });

  it("gives a selected sub-agent step the parent run's status", () => {
    runState.isRunning = true;
    renderPanel(execution("running", "pending"));

    fireEvent.click(screen.getByRole("button", { name: "inner step" }));

    expect(lastDetailProps()).toMatchObject({
      executionId: "sub-exec",
      nodeExecutionId: "inner-exec",
      runStatus: "running",
    });
  });

  it("gives a step of a failed sub-agent that sub-agent's status while the run goes on", () => {
    runState.isRunning = true;
    renderPanel(execution("running", "running", "failed"));

    fireEvent.click(screen.getByRole("button", { name: "inner step" }));

    expect(lastDetailProps()).toMatchObject({
      executionId: "sub-exec",
      nodeExecutionId: "inner-exec",
      runStatus: "failed",
    });
  });

  it("auto-selects the last sub-agent step once the run has finished", () => {
    renderPanel(execution("success", "success"));

    expect(lastDetailProps()).toMatchObject({
      executionId: "sub-exec",
      nodeExecutionId: "inner-exec",
      runStatus: "success",
    });
  });

  it("leaves the step detail unmounted while the run read is refused", () => {
    runState.isRunning = true;
    renderPanel(execution("running", "running"), { runRefused: true });

    expect(detailProps).toHaveBeenCalledTimes(0);
  });
});

// Shape of GET execution detail: nodes carry node_execution (brief) and
// subgraph nodes carry the child run as sub_graph.
const nodeExecution = (id, start, end) => ({
  id,
  status: end ? "success" : "running",
  started_at: `2026-12-01T${start}Z`,
  completed_at: end ? `2026-12-01T${end}Z` : null,
  error_message: null,
});

const subAgentRun = {
  id: "exec-root",
  status: "running",
  input_payload: {},
  output_payload: null,
  started_at: "2026-12-01T10:00:00Z",
  completed_at: null,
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
        status: "running",
        started_at: "2026-12-01T10:00:02Z",
        completed_at: null,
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
            node_execution: nodeExecution("ne-sum", "10:00:04.300"),
            sub_graph: null,
          },
          {
            id: "n-unused",
            type: "atomic",
            name: "Unused",
            node_execution: null,
            sub_graph: null,
          },
        ],
        node_connections: [],
      },
    },
    {
      id: "n-write",
      type: "atomic",
      name: "Writer",
      node_execution: null,
      sub_graph: null,
    },
  ],
  node_connections: [],
};

describe("RunAgentPanel node output list", () => {
  beforeEach(() => {
    runState.isRunning = false;
  });

  it("lists executed nodes and sub-agent nodes and drives the detail panel", () => {
    render(
      <RunAgentPanel
        panelHeight={300}
        onResize={() => {}}
        executionId="exec-root"
        executionData={subAgentRun}
      />,
    );

    const names = ["Planner", "Research agent", "Searcher", "Summariser"];
    for (const name of names) {
      expect(screen.getByText(name)).toBeInTheDocument();
    }
    expect(screen.queryByText("Writer")).not.toBeInTheDocument();
    expect(screen.queryByText("Unused")).not.toBeInTheDocument();

    // Durations come from started_at/completed_at; a running node has none.
    expect(screen.getByText("1.50s")).toBeInTheDocument();
    expect(screen.getByText("3.00s")).toBeInTheDocument();
    expect(screen.getByText("2.25s")).toBeInTheDocument();
    expect(screen.getByText("-")).toBeInTheDocument();

    // The API reports no tokens or cost, so the row shows neither.
    const icons = screen
      .getAllByTestId("svg-color")
      .map((el) => el.dataset.src);
    expect(icons).not.toContain("/assets/icons/ic_tokens.svg");
    expect(icons).not.toContain("/assets/icons/components/ic_cost.svg");

    expect(screen.getByRole("status")).toHaveTextContent("exec-child/ne-sum");

    fireEvent.click(screen.getByText("Planner"));
    expect(screen.getByRole("status")).toHaveTextContent("exec-root/ne-plan");

    fireEvent.click(screen.getByText("Searcher"));
    expect(screen.getByRole("status")).toHaveTextContent(
      "exec-child/ne-search",
    );
  });

  it("shows the error in place of the step list while the run read is refused", () => {
    detailProps.mockClear();
    render(
      <RunAgentPanel
        panelHeight={300}
        onResize={() => {}}
        executionId="exec-root"
        executionData={subAgentRun}
        runRefused
      />,
    );

    // The same run lists these steps when its read is not refused (the test
    // above). A refused read keeps that data, but the step pane shows the
    // error instead of the list and the detail (RunAgentPanel.jsx:101-102).
    expect(
      screen.getByText("Failed to load execution details"),
    ).toBeInTheDocument();
    const names = ["Planner", "Research agent", "Searcher", "Summariser"];
    for (const name of names) {
      expect(screen.queryByText(name)).not.toBeInTheDocument();
    }
    expect(detailProps).not.toHaveBeenCalled();
  });
});
