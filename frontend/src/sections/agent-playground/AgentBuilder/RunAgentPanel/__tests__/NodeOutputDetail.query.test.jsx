/* eslint-disable react/prop-types */
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import useExecutionSync from "../../../hooks/useExecutionSync";
import { resetWorkflowRunStore, useWorkflowRunStore } from "../../../store";
import NodeOutputDetail from "../NodeOutputDetail";
import RunAgentPanel from "../RunAgentPanel";

// Keep the real query hooks, QueryClient and run store; stub the HTTP reads
// and grid UI. The graph is a button that selects the sub-agent's inner step.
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
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <>
      {leftPanel}
      {rightPanel}
    </>
  ),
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
// The run's top-level sub-agent step, read through the run's own execution.
const AGENT_STEP_URL = endpoints.agentPlayground.nodeExecutionDetail(
  "root-exec",
  "agent-exec",
);
const AGENT_STEP_RUNNING = {
  data: {
    result: {
      node_execution_id: "agent-exec",
      status: "running",
      inputs: [],
      outputs: [],
    },
  },
};
const ROOT_URL = endpoints.agentPlayground.executionDetail(
  "graph",
  "root-exec",
);
// The run's own detail: still running, its sub-agent with one inner step.
const LIVE_RUN = {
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
    resetWorkflowRunStore();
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
    const getRoot = vi.fn().mockResolvedValue({ data: { result: LIVE_RUN } });
    // The top-level step stays running; the inner step is pending, then done.
    let innerReads = 0;
    const getStep = vi.fn((url) => {
      if (url === AGENT_STEP_URL) return Promise.resolve(AGENT_STEP_RUNNING);
      innerReads += 1;
      return Promise.resolve(
        innerReads === 1
          ? answer("pending")
          : answer("success", "final answer"),
      );
    });
    const readsOf = (url) =>
      getStep.mock.calls.filter(([read]) => read === url).length;
    vi.spyOn(axios, "get").mockImplementation((url, options) =>
      url === ROOT_URL ? getRoot() : getStep(url, options),
    );
    // A live run, as the builder starts it.
    useWorkflowRunStore.getState().startRun();
    const view = render(
      <QueryClientProvider client={client}>
        <LiveRunPanel />
      </QueryClientProvider>,
    );
    try {
      // While the run is live the panel shows its first top-level step.
      await waitFor(() =>
        expect(getStep).toHaveBeenCalledWith(
          AGENT_STEP_URL,
          expect.anything(),
        ),
      );
      expect(readsOf(STEP_URL)).toBe(0);

      // Selecting the sub-agent's inner step switches the read to the child
      // execution.
      fireEvent.click(screen.getByRole("button", { name: "inner step" }));
      await waitFor(() =>
        expect(client.getQueryData(STEP_KEY)).toEqual(answer("pending")),
      );
      expect(readsOf(STEP_URL)).toBe(1);
      expect(getStep).toHaveBeenLastCalledWith(STEP_URL, expect.anything());

      await advanceTime(2000);
      expect(await screen.findByText(/final answer/)).toBeInTheDocument();
      expect(readsOf(STEP_URL)).toBe(2);
      expect(getStep).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
      await advanceTime(10000);
      expect(readsOf(STEP_URL)).toBe(2);

      getRoot.mockRejectedValue({ statusCode: 403 });
      await advanceTime(4000);
      expect(
        await screen.findByText("Failed to load execution details"),
      ).toBeInTheDocument();
      expect(readsOf(STEP_URL)).toBe(2);
    } finally {
      view.unmount();
      client.clear();
      vi.useRealTimers();
    }
  });

  it.each([403, 404])(
    "stops reading the run and its running step after the first refused run read (%s)",
    async (statusCode) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const client = newClient();
      const getRoot = vi.fn().mockResolvedValue({ data: { result: LIVE_RUN } });
      const getStep = vi.fn().mockResolvedValue(AGENT_STEP_RUNNING);
      vi.spyOn(axios, "get").mockImplementation((url, options) =>
        url === ROOT_URL ? getRoot() : getStep(url, options),
      );
      useWorkflowRunStore.getState().startRun();
      const view = render(
        <QueryClientProvider client={client}>
          <LiveRunPanel />
        </QueryClientProvider>,
      );
      try {
        // The shown step is still running, so it is being polled.
        await waitFor(() =>
          expect(getStep).toHaveBeenCalledWith(
            AGENT_STEP_URL,
            expect.anything(),
          ),
        );
        const rootReads = getRoot.mock.calls.length;
        getRoot.mockRejectedValue({ statusCode });

        await advanceTime(2000);
        expect(
          await screen.findByText("Failed to load execution details"),
        ).toBeInTheDocument();
        // The refused run read is not retried.
        expect(getRoot).toHaveBeenCalledTimes(rootReads + 1);

        // Neither the run nor its step is read again on later ticks.
        const stepReads = getStep.mock.calls.length;
        await advanceTime(10000);
        expect(getRoot).toHaveBeenCalledTimes(rootReads + 1);
        expect(getStep).toHaveBeenCalledTimes(stepReads);
      } finally {
        view.unmount();
        client.clear();
        vi.useRealTimers();
      }
    },
  );

  it.each([403, 404])(
    "polls a running sub-agent step and stops once a read is refused (%s), also when the run then finishes",
    async (statusCode) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const client = newClient();
      try {
        const get = vi
          .spyOn(axios, "get")
          .mockResolvedValueOnce(answer("running"))
          .mockRejectedValueOnce({ statusCode })
          .mockResolvedValue(answer("running"));
        const view = render(<InnerStep client={client} runStatus="running" />);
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

        // The same mounted run finishes: its completion refresh leaves the
        // refused step alone.
        view.rerender(<InnerStep client={client} runStatus="success" />);
        await advanceTime(4000);
        expect(get).toHaveBeenCalledTimes(2);
        expect(
          screen.getByText("Failed to load node details"),
        ).toBeInTheDocument();
      } finally {
        client.clear();
        vi.useRealTimers();
      }
    },
  );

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
