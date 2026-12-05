import { describe, it, expect, vi } from "vitest";
import React from "react";
import { fireEvent, render, screen } from "src/utils/test-utils";
import RunAgentPanel from "../RunAgentPanel";

vi.mock("src/components/AgentGraph", () => ({
  AgentGraph: () => <div data-testid="agent-graph" />,
}));

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <div>
      {leftPanel}
      {rightPanel}
    </div>
  ),
}));

vi.mock("../NodeOutputDetail", () => ({
  default: ({ executionId, nodeExecutionId }) => (
    <output>{`${executionId}/${nodeExecutionId}`}</output>
  ),
}));

vi.mock("../../../store", () => ({
  useWorkflowRunStoreShallow: (selector) => selector({ isRunning: false }),
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="svg-color" data-src={src} />,
}));

vi.mock("src/components/iconify", () => ({
  default: () => <span />,
}));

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
});
