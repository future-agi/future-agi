/* eslint-disable react/prop-types */
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import useExecutionSync from "../../../hooks/useExecutionSync";
import NodeOutputDetail from "../NodeOutputDetail";
import RunAgentPanel from "../RunAgentPanel";

// Keep the real query hooks and QueryClient; stub the HTTP reads and grid UI.
vi.mock("src/components/AgentGraph", () => ({ AgentGraph: () => null }));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ rightPanel }) => rightPanel,
}));

vi.mock("ag-grid-react", async () => {
  const React = await import("react");
  const MockAgGrid = React.forwardRef(function MockAgGrid({ rowData }, _ref) {
    return <pre data-testid="ag-grid-mock">{JSON.stringify(rowData)}</pre>;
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
  default: () => null,
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

const STEP_KEY = [
  "agent-playground",
  "node-execution-detail",
  "sub-exec",
  "inner-exec",
];
const STEP_URL = endpoints.agentPlayground.nodeExecutionDetail(
  "sub-exec",
  "inner-exec",
);

// The node detail endpoint's response, as axios hands it to the query.
const answer = (status, output) => ({
  data: {
    result: {
      node_execution_id: "inner-exec",
      status,
      inputs: output ? [{ port_id: "in", payload: "question" }] : [],
      outputs: output ? [{ port_id: "out", payload: output }] : [],
    },
  },
});

const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });

// A sub-agent's inner step, read through the sub-agent's own execution.
const InnerStep = ({ client, runStatus }) => (
  <QueryClientProvider client={client}>
    <NodeOutputDetail
      executionId="sub-exec"
      nodeExecutionId="inner-exec"
      runStatus={runStatus}
    />
  </QueryClientProvider>
);

function LiveRunPanel() {
  const { executionData, isExecutionRefused } = useExecutionSync(
    "graph",
    "root-exec",
  );
  return (
    <RunAgentPanel
      executionId="root-exec"
      executionData={executionData}
      runRefused={isExecutionRefused}
      panelHeight={300}
      onResize={vi.fn()}
    />
  );
}

const advanceTime = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

describe("NodeOutputDetail - step reads through the query cache", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("reads a pending step again when it is shown after its run finished", async () => {
    const client = newClient();
    let current = answer("pending");
    const get = vi
      .spyOn(axios, "get")
      .mockImplementation(() => Promise.resolve(current));
    try {
      const live = render(<InnerStep client={client} runStatus="running" />);
      await waitFor(() =>
        expect(client.getQueryData(STEP_KEY)).toEqual(answer("pending")),
      );
      // The view goes away mid-run (a failed run refresh) and comes back
      // once the run is over, well inside the step's freshness window.
      live.unmount();
      current = answer("success", "final answer");
      const readsBefore = get.mock.calls.length;

      render(<InnerStep client={client} runStatus="success" />);

      expect(await screen.findByText(/final answer/)).toBeInTheDocument();
      expect(get.mock.calls.length).toBeGreaterThan(readsBefore);
      expect(get).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
    } finally {
      client.clear();
    }
  });

  it("reads the step again when its only answer was sent before the run finished", async () => {
    const client = newClient();
    let answerFirstRead;
    const get = vi
      .spyOn(axios, "get")
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answerFirstRead = resolve;
          }),
      )
      .mockImplementation(() =>
        Promise.resolve(answer("success", "final answer")),
      );
    try {
      const view = render(<InnerStep client={client} runStatus="running" />);
      await waitFor(() => expect(get).toHaveBeenCalledTimes(1));

      view.rerender(<InnerStep client={client} runStatus="success" />);
      await act(async () => {
        answerFirstRead(answer("running"));
      });

      expect(await screen.findByText(/final answer/)).toBeInTheDocument();
      expect(get).toHaveBeenCalledTimes(2);
    } finally {
      client.clear();
    }
  });

  it("shows the child's polled final output without rereading it on later ticks or a refused run refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const client = newClient();
    const rootUrl = endpoints.agentPlayground.executionDetail(
      "graph",
      "root-exec",
    );
    const root = {
      status: "running",
      nodes: [
        {
          id: "agent",
          node_execution: { id: "agent-exec", status: "running" },
          sub_graph: {
            id: "sub-exec",
            nodes: [{ id: "inner", node_execution: { id: "inner-exec" } }],
          },
        },
      ],
    };
    const getRoot = vi.fn().mockResolvedValue({ data: { result: root } });
    const getStep = vi
      .fn()
      .mockResolvedValueOnce(answer("pending"))
      .mockResolvedValue(answer("success", "final answer"));
    vi.spyOn(axios, "get").mockImplementation((url, options) =>
      url === rootUrl ? getRoot() : getStep(url, options),
    );
    const view = render(
      <QueryClientProvider client={client}>
        <LiveRunPanel />
      </QueryClientProvider>,
    );
    try {
      await waitFor(() =>
        expect(client.getQueryData(STEP_KEY)).toEqual(answer("pending")),
      );
      expect(getStep).toHaveBeenCalledTimes(1);
      expect(getStep).toHaveBeenCalledWith(STEP_URL, expect.anything());

      await advanceTime(2000);
      expect(await screen.findByText(/final answer/)).toBeInTheDocument();
      expect(getStep).toHaveBeenNthCalledWith(2, STEP_URL, expect.anything());
      await advanceTime(10000);
      expect(getStep).toHaveBeenCalledTimes(2);

      getRoot.mockRejectedValue({ statusCode: 403 });
      await advanceTime(4000);
      expect(
        await screen.findByText("Failed to load execution details"),
      ).toBeInTheDocument();
      expect(getStep).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      client.clear();
      vi.useRealTimers();
    }
  });

  it("polls a running sub-agent step and stops once a read is refused", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const client = newClient();
    try {
      const get = vi
        .spyOn(axios, "get")
        .mockResolvedValueOnce(answer("running"))
        .mockRejectedValueOnce({ statusCode: 403 })
        .mockResolvedValue(answer("running"));
      render(<InnerStep client={client} runStatus="running" />);
      await waitFor(() =>
        expect(client.getQueryData(STEP_KEY)).toEqual(answer("running")),
      );

      await advanceTime(2000);
      // The timer sends the second read, for the selected sub-agent step.
      expect(get).toHaveBeenCalledTimes(2);
      expect(get).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
      expect(
        await screen.findByText("Failed to load node details"),
      ).toBeInTheDocument();

      await advanceTime(10000);
      expect(get).toHaveBeenCalledTimes(2);
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();
    } finally {
      client.clear();
      vi.useRealTimers();
    }
  });

  it("offers Retry after one automatic retry of a transient failure", async () => {
    const client = newClient();
    const get = vi
      .spyOn(axios, "get")
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockImplementation(() =>
        Promise.resolve(answer("success", "final answer")),
      );
    try {
      render(<InnerStep client={client} runStatus="running" />);

      const retry = await screen.findByRole("button", { name: "Retry" });
      expect(get).toHaveBeenCalledTimes(2);
      fireEvent.click(retry);

      expect(await screen.findByText(/final answer/)).toBeInTheDocument();
      expect(get).toHaveBeenCalledTimes(3);
    } finally {
      client.clear();
    }
  });
});
