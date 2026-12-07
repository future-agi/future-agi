import { describe, it, expect, vi, beforeEach } from "vitest";
import { render } from "@testing-library/react";
import ExecutionDetailView from "../ExecutionDetailView";
import { useGetExecutionDetail } from "src/api/agent-playground/agent-playground";

const { detailProps } = vi.hoisted(() => ({ detailProps: vi.fn() }));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetExecutionDetail: vi.fn(),
}));

vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

vi.mock("../../AgentBuilder/RunAgentPanel/NodeOutputDetail", () => ({
  default: (props) => {
    detailProps(props);
    return null;
  },
}));

vi.mock("src/components/AgentGraph", () => ({ AgentGraph: () => null }));

vi.mock("src/components/AgentGraph/layoutUtils", () => ({
  START_ID: "__start__",
  END_ID: "__end__",
}));

vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ rightPanel }) => rightPanel,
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
