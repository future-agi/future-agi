/* eslint-disable react/prop-types */
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import NodeOutputDetail from "../NodeOutputDetail";

// The real detail hook and QueryClient; only the HTTP reads are stubbed.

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
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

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

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      // The timer sends the second read, for the selected sub-agent step.
      expect(get).toHaveBeenCalledTimes(2);
      expect(get).toHaveBeenLastCalledWith(STEP_URL, expect.anything());
      expect(
        await screen.findByText("Failed to load node details"),
      ).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      expect(get).toHaveBeenCalledTimes(2);
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();
    } finally {
      client.clear();
      vi.useRealTimers();
    }
  });

  it("offers Retry after a failed first read and reads the step again", async () => {
    const client = newClient();
    const get = vi
      .spyOn(axios, "get")
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockImplementation(() =>
        Promise.resolve(answer("success", "final answer")),
      );
    try {
      render(<InnerStep client={client} runStatus="running" />);

      fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

      expect(await screen.findByText(/final answer/)).toBeInTheDocument();
      expect(get).toHaveBeenCalledTimes(2);
    } finally {
      client.clear();
    }
  });
});
