/* eslint-disable react/prop-types */
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import useExecutionSync from "../../../hooks/useExecutionSync";
import { resetWorkflowRunStore, useWorkflowRunStore } from "../../../store";
import NodeOutputDetail from "../NodeOutputDetail";
import RunAgentPanel from "../RunAgentPanel";

// The query hooks, query client and run store are the real ones; the HTTP
// reads and the grid UI are stubbed. The graph is a single button that
// selects the sub-agent's inner step.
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

// Both panes render together, without the drag handle between them.
vi.mock("src/components/resizablePanels/ResizablePanels", () => {
  const BothPanes = ({ leftPanel, rightPanel }) => (
    <>
      {leftPanel}
      {rightPanel}
    </>
  );
  return { default: BothPanes };
});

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

// The run, its top-level sub-agent step, the sub-agent's own execution and
// that execution's inner step.
const GRAPH = "graph";
const RUN = "root-exec";
const AGENT_STEP = "agent-exec";
const SUB_RUN = "sub-exec";
const INNER_STEP = "inner-exec";

const RUN_URL = endpoints.agentPlayground.executionDetail(GRAPH, RUN);
const AGENT_STEP_URL = endpoints.agentPlayground.nodeExecutionDetail(
  RUN,
  AGENT_STEP,
);
const STEP_URL = endpoints.agentPlayground.nodeExecutionDetail(
  SUB_RUN,
  INNER_STEP,
);
const STEP_KEY = [
  "agent-playground",
  "node-execution-detail",
  SUB_RUN,
  INNER_STEP,
];

// A step detail response as axios hands it to the query (before `select`).
const stepDetail = (stepId, status, output) => ({
  data: {
    result: {
      node_execution_id: stepId,
      status,
      inputs: output ? [{ port_id: "in", payload: "question" }] : [],
      outputs: output ? [{ port_id: "out", payload: output }] : [],
    },
  },
});
const innerReply = (status, output) => stepDetail(INNER_STEP, status, output);
const AGENT_STEP_RUNNING = stepDetail(AGENT_STEP, "running");

// The run's own detail while it is live: its one top-level step is a
// sub-agent, still running, whose own execution holds one inner step.
const INNER_NODE = { id: "inner", node_execution: { id: INNER_STEP } };
const AGENT_NODE = {
  id: "agent",
  node_execution: { id: AGENT_STEP, status: "running" },
  sub_graph: { id: SUB_RUN, nodes: [INNER_NODE] },
};
const LIVE_RUN = { status: "running", nodes: [AGENT_NODE] };

// The error titles of the run panel and of the step view.
const RUN_ERROR = "Failed to load execution details";
const STEP_ERROR = "Failed to load node details";

let queryClient;
let httpGet;
let clockFaked = false;

// Per-test set-up, in this order: the clock (fake for the polling tests,
// still moving with real time so waitFor keeps working), a fresh query
// client that retries a failed read once with no delay, and the axios.get
// stub.
const prepare = ({ fakeClock = false } = {}) => {
  clockFaked = fakeClock;
  if (fakeClock) vi.useFakeTimers({ shouldAdvanceTime: true });
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: 1, retryDelay: 0 } },
  });
  httpGet = vi.spyOn(axios, "get");
};

const inClient = (ui) => (
  <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
);

const cachedStep = () => queryClient.getQueryData(STEP_KEY);
const findFinalOutput = () => screen.findByText(/final answer/);

// Moves the fake clock on inside act, so the reads it sets off and the
// renders they cause settle before the next assertion.
async function elapse(duration) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(duration);
  });
}

// The sub-agent's inner step, read through the sub-agent's own execution.
const SubAgentStep = ({ runStatus }) => (
  <NodeOutputDetail
    executionId={SUB_RUN}
    nodeExecutionId={INNER_STEP}
    runStatus={runStatus}
  />
);

// The run panel fed by the builder's run sync, so the run's reads, a refused
// one included, reach it as they do in the builder.
function SyncedRunPanel() {
  const runSync = useExecutionSync(GRAPH, RUN);
  return (
    <RunAgentPanel
      panelHeight={300}
      onResize={() => {}}
      executionId={RUN}
      executionData={runSync.executionData}
      runRefused={runSync.isExecutionRefused}
    />
  );
}

// Answers the run's own read with `run` and every step read with `step`.
const routeReads = ({ run, step }) =>
  httpGet.mockImplementation((url, options) =>
    url === RUN_URL ? run() : step(url, options),
  );

// Starts a run as the builder does and mounts its panel, which reads the
// run's first top-level step while the run is live.
const mountLiveRun = async (stepRead) => {
  useWorkflowRunStore.getState().startRun();
  render(inClient(<SyncedRunPanel />));
  await waitFor(() => {
    expect(stepRead).toHaveBeenCalledWith(AGENT_STEP_URL, expect.anything());
  });
};

describe("NodeOutputDetail - step detail reads on a real query client", () => {
  afterEach(() => {
    // Unmount first, so no polling view is left on a cleared client.
    cleanup();
    queryClient.clear();
    if (clockFaked) vi.useRealTimers();
    vi.restoreAllMocks();
    resetWorkflowRunStore();
  });

  it("reads a pending step again when it is shown after its run finished", async () => {
    prepare();
    let reply = innerReply("pending");
    httpGet.mockImplementation(async () => reply);
    const live = render(inClient(<SubAgentStep runStatus="running" />));
    await waitFor(() => expect(cachedStep()).toEqual(innerReply("pending")));
    // The view goes away mid-run (a failed run refresh) and comes back once
    // the run is over, well inside the step's freshness window.
    live.unmount();
    reply = innerReply("success", "final answer");
    const readsBefore = httpGet.mock.calls.length;

    render(inClient(<SubAgentStep runStatus="success" />));

    expect(await findFinalOutput()).toBeInTheDocument();
    expect(httpGet.mock.calls.length).toBeGreaterThan(readsBefore);
    expect(httpGet).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
  });

  it("reads the step again when its only answer was sent before the run finished", async () => {
    prepare();
    let settleFirstRead;
    httpGet
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            settleFirstRead = resolve;
          }),
      )
      .mockImplementation(async () => innerReply("success", "final answer"));
    const view = render(inClient(<SubAgentStep runStatus="running" />));
    await waitFor(() => expect(httpGet).toHaveBeenCalledTimes(1));

    view.rerender(inClient(<SubAgentStep runStatus="success" />));
    await act(async () => {
      settleFirstRead(innerReply("running"));
    });

    expect(await findFinalOutput()).toBeInTheDocument();
    expect(httpGet).toHaveBeenCalledTimes(2);
  });

  it("shows a sub-agent step's polled final output, then reads it no more on later ticks or after a refused run read", async () => {
    prepare({ fakeClock: true });
    const runRead = vi.fn().mockResolvedValue({ data: { result: LIVE_RUN } });
    // The top-level step stays running; the inner step answers pending once,
    // then done.
    const innerRead = vi
      .fn()
      .mockResolvedValueOnce(innerReply("pending"))
      .mockImplementation(async () => innerReply("success", "final answer"));
    const stepRead = vi.fn((url) =>
      url === AGENT_STEP_URL
        ? Promise.resolve(AGENT_STEP_RUNNING)
        : innerRead(),
    );
    const innerStepReads = () =>
      stepRead.mock.calls.filter(([url]) => url === STEP_URL).length;
    routeReads({ run: runRead, step: stepRead });

    // While the run is live the panel shows its first top-level step.
    await mountLiveRun(stepRead);
    expect(innerStepReads()).toBe(0);

    // Picking the sub-agent's inner step moves the read to the sub-agent's
    // own execution.
    fireEvent.click(screen.getByRole("button", { name: "inner step" }));
    await waitFor(() => expect(cachedStep()).toEqual(innerReply("pending")));
    expect(innerStepReads()).toBe(1);
    expect(stepRead).toHaveBeenLastCalledWith(STEP_URL, expect.anything());

    await elapse(2000);
    expect(await findFinalOutput()).toBeInTheDocument();
    expect(innerStepReads()).toBe(2);
    expect(stepRead).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
    await elapse(10000);
    expect(innerStepReads()).toBe(2);

    runRead.mockRejectedValue({ statusCode: 403 });
    await elapse(4000);
    expect(await screen.findByText(RUN_ERROR)).toBeInTheDocument();
    expect(innerStepReads()).toBe(2);
  });

  it.each([403, 404])(
    "stops reading the run and its running step after the first refused run read (%s)",
    async (statusCode) => {
      prepare({ fakeClock: true });
      const runRead = vi.fn().mockResolvedValue({ data: { result: LIVE_RUN } });
      const stepRead = vi.fn().mockResolvedValue(AGENT_STEP_RUNNING);
      routeReads({ run: runRead, step: stepRead });

      // The shown step is still running, so it is being polled.
      await mountLiveRun(stepRead);
      const runReadsBefore = runRead.mock.calls.length;
      runRead.mockRejectedValue({ statusCode });

      await elapse(2000);
      expect(await screen.findByText(RUN_ERROR)).toBeInTheDocument();
      // The refused run read is not retried.
      expect(runRead).toHaveBeenCalledTimes(runReadsBefore + 1);

      // Neither the run nor its step is read again on later ticks.
      const stepReadsBefore = stepRead.mock.calls.length;
      await elapse(10000);
      expect(runRead).toHaveBeenCalledTimes(runReadsBefore + 1);
      expect(stepRead).toHaveBeenCalledTimes(stepReadsBefore);
    },
  );

  it.each([403, 404])(
    "polls a running sub-agent step and stops once a read is refused (%s), also when the run then finishes",
    async (statusCode) => {
      prepare({ fakeClock: true });
      httpGet
        .mockResolvedValueOnce(innerReply("running"))
        .mockRejectedValueOnce({ statusCode })
        .mockResolvedValue(innerReply("running"));
      const view = render(inClient(<SubAgentStep runStatus="running" />));
      await waitFor(() => expect(cachedStep()).toEqual(innerReply("running")));

      // The timer sends the second read, for the selected sub-agent step.
      await elapse(2000);
      expect(httpGet).toHaveBeenCalledTimes(2);
      expect(httpGet).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
      expect(await screen.findByText(STEP_ERROR)).toBeInTheDocument();

      await elapse(10000);
      expect(httpGet).toHaveBeenCalledTimes(2);
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();

      // The same mounted run finishes: its completion refresh leaves the
      // refused step alone.
      view.rerender(inClient(<SubAgentStep runStatus="success" />));
      await elapse(4000);
      expect(httpGet).toHaveBeenCalledTimes(2);
      expect(screen.getByText(STEP_ERROR)).toBeInTheDocument();
    },
  );

  it("offers Retry once a transient failure has used its one automatic retry", async () => {
    prepare();
    const unavailable = { statusCode: 503 };
    httpGet
      .mockRejectedValueOnce(unavailable)
      .mockRejectedValueOnce(unavailable)
      .mockImplementation(async () => innerReply("success", "final answer"));
    render(inClient(<SubAgentStep runStatus="running" />));

    const retryButton = await screen.findByRole("button", { name: "Retry" });
    expect(httpGet).toHaveBeenCalledTimes(2);
    fireEvent.click(retryButton);

    expect(await findFinalOutput()).toBeInTheDocument();
    expect(httpGet).toHaveBeenCalledTimes(3);
  });
});
