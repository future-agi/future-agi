/* eslint-disable react/prop-types */
// Grade (step 30): the Matching row printed costs with seven or eight
// decimals ("0.00006123") and token counts as bare numbers. Spend reads in
// USD with two decimals ("<$0.01" under a cent) and Tokens
// "220 tokens (58 in, 162 out)"; the exact value stays on hover.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TaskLivePreview from "../TaskLivePreview";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  readQuery: axiosGetMock,
  default: { get: axiosGetMock },
  endpoints: {
    project: {
      getSpansForObserveProject: () => "/tracer/observe-project-spans/",
      getTracesForObserveProject: () => "/tracer/observe-project-traces/",
      projectSessionList: () => "/tracer/project-session-list/",
      getTrace: (id) => `/tracer/trace/${id}/`,
      getObservationSpan: (id) => `/tracer/span/${id}/`,
      traceSession: "/tracer/trace-session/",
      getCallLogs: "/tracer/call-logs/",
      getVoiceCallDetail: "/tracer/voice-call-detail/",
    },
  },
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({
    data: { name: "Checkout assistant", source: "api" },
    isSuccess: true,
    isError: false,
    isFetching: false,
    refetch: () => {},
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon">{icon}</span>,
}));

vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => <span>json value</span>,
}));

vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div>eval result</div>,
}));

vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => <div>span rows</div>,
}));

const PROJECT_ID = "0b7c2a7e-5f7d-4c55-9a43-3f0f5d1c2b9e";
const SPAN_ROW = {
  span_id: "span-1",
  trace_id: "trace-1",
  project_id: PROJECT_ID,
  project: PROJECT_ID,
  start_time: "2026-11-25T10:00:00.123456Z",
  observation_type: "LLM",
  service_name: "test-service",
  _version: "1",
  cost: 0.00006123,
  prompt_tokens: 58,
  completion_tokens: 162,
  total_tokens: 220,
};

const previewRead = async (url) => {
  if (url === "/tracer/observe-project-spans/")
    return {
      data: {
        status: true,
        result: {
          table: [SPAN_ROW],
          metadata: { total_rows: 1, has_more: false, next_cursor: null },
          config: [],
        },
      },
    };
  if (url === "/tracer/span/span-1/")
    return {
      data: {
        status: true,
        result: { observation_span: { ...SPAN_ROW, id: SPAN_ROW.span_id } },
      },
    };
  throw new Error(`Unexpected GET ${url}`);
};

const renderPreview = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function Harness() {
    const { control } = useForm({
      defaultValues: {
        filters: [],
        startDate: null,
        endDate: null,
        rowType: "spans",
        evalsDetails: [],
      },
    });
    return <TaskLivePreview control={control} projectId={PROJECT_ID} />;
  }
  return render(
    <QueryClientProvider client={queryClient}>
      <Harness />
    </QueryClientProvider>,
  );
};

// The value beside a column label: the nearest box around the label that
// holds a value is that label's own row.
const valueOf = (label) => {
  let node = screen.getByText(label, { exact: true });
  while (node && !node.querySelector('[data-testid="row-plain-value"]'))
    node = node.parentElement;
  return node?.querySelector('[data-testid="row-plain-value"]') ?? null;
};

describe("TaskLivePreview — Matching row spend and tokens", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosGetMock.mockImplementation(previewRead);
  });

  it("shows spend under a cent as <$0.01, exact on hover", async () => {
    renderPreview();

    await screen.findByText("Spend", { exact: true });
    const cost = valueOf("Spend");
    expect(cost).toHaveTextContent("<$0.01");
    expect(cost).not.toHaveTextContent("0.00006123");
    expect(cost).toHaveAttribute("title", "$0.00006123");
  });

  it("reads tokens with the in and out counts", async () => {
    renderPreview();

    await screen.findByText("Tokens", { exact: true });
    const total = valueOf("Tokens");
    expect(total).toHaveTextContent("220 tokens (58 in, 162 out)");
    expect(total).toHaveAttribute("title", "220");
  });
});
