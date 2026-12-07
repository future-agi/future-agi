import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import RunAgentPanel from "../RunAgentPanel";

const { detailProps, runState } = vi.hoisted(() => ({
  detailProps: vi.fn(),
  runState: { isRunning: false },
}));

vi.mock("../NodeOutputDetail", () => ({
  default: (props) => {
    detailProps(props);
    return null;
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
    <>
      {leftPanel}
      {rightPanel}
    </>
  ),
}));

vi.mock("../../../components/PanelErrorBoundary", () => ({
  default: ({ children }) => children,
}));

vi.mock("../../../store", () => ({
  useWorkflowRunStoreShallow: (selector) => selector(runState),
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

  it("does not show a run as live when its latest read was refused", () => {
    runState.isRunning = true;
    renderPanel(execution("running", "running"), { runRefused: true });

    expect(lastDetailProps()).toMatchObject({
      executionId: "root-exec",
      nodeExecutionId: "first-exec",
    });
    expect(lastDetailProps().runStatus).toBeUndefined();
  });
});
