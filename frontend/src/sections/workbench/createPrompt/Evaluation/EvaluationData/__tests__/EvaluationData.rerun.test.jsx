/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import EvaluationData from "../EvaluationData";
import EvaluationCellRenderer from "../../../EvaluationCellRenderer";
import { OriginTypes } from "src/sections/common/DevelopCellRenderer/CellRenderers/cellRendererHelper";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  runEvalFn: vi.fn(),
  lastRowData: [],
}));

vi.mock("react-router", () => ({
  useParams: () => ({ id: "template-1" }),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => h.get(...args) },
  endpoints: {
    develop: {
      runPrompt: {
        getEvaluationData: (id) => `/model-hub/develops/prompt/${id}/evals/`,
      },
    },
  },
}));

vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useRunEvalMutation: (_id, onSuccess) => ({
    mutate: (payload, opts) => {
      Promise.resolve(h.runEvalFn(payload))
        .then(() => {
          onSuccess?.();
          opts?.onSuccess?.();
        })
        .catch((err) => {
          opts?.onError?.(err);
        });
    },
  }),
}));

vi.mock("../../context/WorkbenchEvaluationContext", () => ({
  useWorkbenchEvaluationContext: () => ({
    showPrompts: false,
    versions: ["v1"],
    showVariables: false,
    setVariables: vi.fn(),
    setShowVariables: vi.fn(),
    isEvaluationDrawerOpen: false,
  }),
}));

vi.mock("src/hooks/use-ag-theme", () => ({
  useAgThemePrompt: () => ({
    withParams: () => ({}),
  }),
}));

vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/utils/logger", () => ({ default: { error: vi.fn() } }));
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
  };
});
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => vi.fn(),
}));
vi.mock(
  "src/sections/develop-detail/Common/SingleImageViewer/SingleImageViewerProvider",
  () => ({
    default: ({ children }) => <div>{children}</div>,
  }),
);
vi.mock("src/utils/safe-markdown", () => ({
  default: ({ children }) => <span>{children}</span>,
}));
vi.mock("src/components/CellActionButton/CellRunButton", () => ({
  default: ({ show, onClick, children }) => (
    <div>
      {children}
      {show && (
        <button type="button" onClick={onClick}>
          Run evaluation
        </button>
      )}
    </div>
  ),
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({
    default: () => <div data-testid="running-skeleton">Loading...</div>,
  }),
);
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/EvaluateCellRendererWrapper",
  () => ({
    default: ({ value }) => <div data-testid="eval-value">{value}</div>,
  }),
);
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/ErrorCellRenderer",
  () => ({
    default: () => <div data-testid="eval-error">Error</div>,
  }),
);
vi.mock(
  "../../../Playground/OutputSection/PromptLoading/PromptLoading",
  () => ({
    default: () => <div data-testid="prompt-loading" />,
  }),
);
vi.mock("../../../Playground/OutputSection/ThinkingBlock", () => ({
  default: () => null,
}));

vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: React.forwardRef(function MockAgGrid(
    { rowData = [], columnDefs = [] },
    ref,
  ) {
    h.lastRowData = rowData;
    React.useImperativeHandle(ref, () => ({
      api: {
        stopEditing: vi.fn(),
        getDisplayedRowAtIndex: (idx) => ({ data: rowData[idx] }),
        getDisplayedRowCount: () => rowData.length,
      },
    }));

    const evalGroup = columnDefs.find((c) => c.field === "eval1");
    const evalChild = evalGroup?.children?.[0];
    if (!evalChild || !rowData.length) return <div data-testid="mock-grid" />;

    return (
      <div data-testid="mock-grid">
        {rowData.map((row, idx) => (
          <EvaluationCellRenderer
            key={row.id ?? idx}
            value={row["eval1-v1"]}
            node={{ rowIndex: idx }}
            colDef={{ headerComponentParams: { col: {} } }}
            column={{
              colDef: {
                originType: OriginTypes.EVALUATION,
                cellRendererParams: evalChild.cellRendererParams,
                headerComponentParams: evalChild.headerComponentParams,
              },
            }}
          />
        ))}
      </div>
    );
  }),
}));

const makeErrorPayload = () => ({
  data: {
    result: {
      variables: { topic: ["cats"] },
      v1: {
        model_detail: {},
        messages: [],
        output: ["Meow"],
        eval_names: [{ id: "eval1", name: "Accuracy", reverse_output: false }],
        eval_status: { eval1: "Completed" },
        eval_output: {
          eval1: [
            {
              output: "missing key",
              value: null,
              status: "Error",
              meta: {
                response_time_ms: 0,
                reason: "missing key",
                failure: true,
                token_count: 0,
              },
            },
          ],
        },
      },
    },
  },
});

const makeIdleNotStartedPayload = () => ({
  data: {
    result: {
      variables: { topic: ["cats"] },
      v1: {
        model_detail: {},
        messages: [],
        output: ["Meow"],
        eval_names: [{ id: "eval1", name: "Accuracy", reverse_output: false }],
        eval_status: { eval1: "NotStarted" },
        eval_output: {
          eval1: [],
        },
      },
    },
  },
});

const clients = [];

const tickMs = (ms = 10) => new Promise((resolve) => setTimeout(resolve, ms));

const renderEvaluationData = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme()}>
        <EvaluationData />
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return client;
};

describe("EvaluationData optimistic Running cell reset on identical refetch", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.lastRowData = [];
  });

  afterEach(() => {
    cleanup();
    clients.splice(0).forEach((c) => c.clear());
  });

  it("clears the optimistic Running skeleton and restores the run button when refetch returns a deep-equal payload", async () => {
    // Both initial load and post-rerun refetch return deep-equal payloads so
    // React Query structural sharing keeps the evaluationData reference identical
    // while advancing dataUpdatedAt.
    h.get.mockImplementation(() => Promise.resolve(makeErrorPayload()));

    let resolvePost;
    h.runEvalFn.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    renderEvaluationData();

    // Initial Error cell renders with a clickable Run evaluation button.
    await screen.findByTestId("eval-error");
    const runBtn = screen.getByRole("button", { name: "Run evaluation" });
    expect(screen.queryByTestId("running-skeleton")).not.toBeInTheDocument();

    // Clicking rerun optimistically switches the cell to Running (skeleton, no button).
    fireEvent.click(runBtn);
    await screen.findByTestId("running-skeleton");
    expect(
      screen.queryByRole("button", { name: "Run evaluation" }),
    ).not.toBeInTheDocument();

    // POST resolves -> invalidates query -> refetch returns deep-equal Error payload.
    await tickMs();
    const callsBefore = h.get.mock.calls.length;
    resolvePost();

    await waitFor(() => {
      expect(h.get.mock.calls.length).toBeGreaterThan(callsBefore);
    });

    // Cell must leave Running skeleton and restore Error + Run evaluation button.
    await screen.findByTestId("eval-error");
    expect(screen.queryByTestId("running-skeleton")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run evaluation" }),
    ).toBeEnabled();
  });

  it("does not revert edited variable cells when a deep-equal poll advances dataUpdatedAt", async () => {
    h.get.mockImplementation(() => Promise.resolve(makeIdleNotStartedPayload()));
    const client = renderEvaluationData();

    await screen.findByRole("button", { name: "Run evaluation" });
    expect(h.lastRowData[0].topic).toBe("cats");

    // Simulate an in-place AG Grid variable edit on the saved row.
    h.lastRowData[0].topic = "dogs";

    await tickMs();
    const callsBefore = h.get.mock.calls.length;
    await client.refetchQueries({ queryKey: ["evaluations-workbench"] });
    await waitFor(() => {
      expect(h.get.mock.calls.length).toBeGreaterThan(callsBefore);
    });

    expect(h.lastRowData[0].topic).toBe("dogs");
  });

  it("does not reset streamed Output chunks when a deep-equal poll advances dataUpdatedAt", async () => {
    h.get.mockImplementation(() => Promise.resolve(makeIdleNotStartedPayload()));
    const client = renderEvaluationData();

    await screen.findByRole("button", { name: "Run evaluation" });
    expect(h.lastRowData[0]["Output-v1"]).toBe("Meow");

    // Simulate resultSetter writing streamed output chunks via rowNode.setDataValue.
    h.lastRowData[0]["Output-v1"] = "Meow streamed chunk";

    await tickMs();
    const callsBefore = h.get.mock.calls.length;
    await client.refetchQueries({ queryKey: ["evaluations-workbench"] });
    await waitFor(() => {
      expect(h.get.mock.calls.length).toBeGreaterThan(callsBefore);
    });

    expect(h.lastRowData[0]["Output-v1"]).toBe("Meow streamed chunk");
  });

  it("keeps the optimistic Running cell when a deep-equal poll arrives before the rerun POST settles", async () => {
    h.get.mockImplementation(() => Promise.resolve(makeIdleNotStartedPayload()));

    let resolvePost;
    h.runEvalFn.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const client = renderEvaluationData();

    const runBtn = await screen.findByRole("button", {
      name: "Run evaluation",
    });

    // Click rerun -> cell enters optimistic Running state while POST is still pending.
    fireEvent.click(runBtn);
    await screen.findByTestId("running-skeleton");
    expect(
      screen.queryByRole("button", { name: "Run evaluation" }),
    ).not.toBeInTheDocument();

    // A 5s poll lands BEFORE the POST settles -> optimistic Running cell must stay intact.
    await tickMs();
    const callsBeforePoll = h.get.mock.calls.length;
    await client.refetchQueries({ queryKey: ["evaluations-workbench"] });
    await waitFor(() => {
      expect(h.get.mock.calls.length).toBeGreaterThan(callsBeforePoll);
    });

    expect(screen.getByTestId("running-skeleton")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Run evaluation" }),
    ).not.toBeInTheDocument();

    // Once the POST settles and the post-settle refetch lands, ONLY that cell resyncs.
    await tickMs();
    const callsBeforeSettle = h.get.mock.calls.length;
    resolvePost();
    await waitFor(() => {
      expect(h.get.mock.calls.length).toBeGreaterThan(callsBeforeSettle);
    });

    await screen.findByRole("button", { name: "Run evaluation" });
    expect(screen.queryByTestId("running-skeleton")).not.toBeInTheDocument();
  });
});
