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

const execution = (status, innerStatus) => ({
  status,
  nodes: [
    { id: "first", nodeExecution: { id: "first-exec", status: "success" } },
    {
      id: "agent",
      nodeExecution: { id: "agent-exec", status: "running" },
      subGraph: {
        id: "sub-exec",
        nodes: [
          {
            id: "inner",
            nodeExecution: { id: "inner-exec", status: innerStatus },
          },
        ],
      },
    },
  ],
});

const lastDetailProps = () => detailProps.mock.calls.at(-1)[0];

const renderPanel = (executionData) =>
  render(
    <RunAgentPanel
      panelHeight={300}
      onResize={vi.fn()}
      executionId="root-exec"
      executionData={executionData}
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

  it("auto-selects the last sub-agent step once the run has finished", () => {
    renderPanel(execution("success", "success"));

    expect(lastDetailProps()).toMatchObject({
      executionId: "sub-exec",
      nodeExecutionId: "inner-exec",
      runStatus: "success",
    });
  });
});
