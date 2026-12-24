import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import { flattenTrace } from "src/sections/common/Align/normalize";

// The trace that a prompt experiment keeps with a result, as
// GET /tracer/trace/<id>/ answers it. The shape is the one that
// test_the_trace_of_a_prompt_run_opens_like_any_other
// (model_hub/tests/test_experiment_evidence_shown.py) reads from the server.

const mocks = vi.hoisted(() => ({
  trace: null,
  headerProps: vi.fn(),
  spanPaneProps: vi.fn(),
}));

const TRACE_ID = "2ad3e23f-c143-4337-bf24-9d216286c82a";
const span = (values) => ({
  project: null,
  project_version: null,
  trace: TRACE_ID,
  start_time: "2026-12-24T16:52:21.638539+00:00",
  end_time: "2026-12-24T16:52:26.102290+00:00",
  output: "Paris",
  prompt_tokens: null,
  completion_tokens: null,
  total_tokens: null,
  status: "OK",
  status_message: null,
  tags: [],
  metadata: { source: "recorded_trace" },
  span_events: [],
  span_attributes: {
    "fi.experiment.run_id": "841ae4ce-ee85-5dbb-8ea1-e3351087654e",
    "fi.experiment.example_id": "524bce01-8b90-56d1-8907-de00526b3c76",
    "fi.experiment.trial": 1,
  },
  ...values,
});
const RECORDED = {
  trace: {
    id: TRACE_ID,
    project: null,
    project_version: null,
    name: "native.prompt.trial",
    metadata: {
      source: "recorded_trace",
      experiment_run_id: "841ae4ce-ee85-5dbb-8ea1-e3351087654e",
      example_id: "524bce01-8b90-56d1-8907-de00526b3c76",
      trial_number: 1,
    },
    input: { question: "France" },
    output: "Paris",
    error: false,
    session: null,
    external_id: null,
    tags: [],
  },
  observation_spans: [
    {
      observation_span: span({
        id: "53f42f2472e44b3a",
        parent_span_id: null,
        name: "native.prompt.trial",
        observation_type: "chain",
        latency_ms: 5120.5,
        model: null,
        input: { question: "France" },
        cost: null,
      }),
      children: [
        {
          observation_span: span({
            id: "9b1c4d8e0f317f3b",
            parent_span_id: "53f42f2472e44b3a",
            name: "gpt-4o",
            observation_type: "llm",
            latency_ms: 4463.75071600005,
            model: "gpt-4o",
            input: [
              { role: "user", content: "What is the capital of France?" },
            ],
            prompt_tokens: 7,
            completion_tokens: 5,
            total_tokens: 12,
            cost: 0.000087,
          }),
          children: [],
          eval_scores: [],
          annotations: [],
        },
      ],
      eval_scores: [],
      annotations: [],
    },
  ],
  summary: {
    total_spans: 2,
    total_duration_ms: 5120.5,
    total_tokens: 12,
    total_prompt_tokens: 7,
    total_completion_tokens: 5,
    total_cost: 0.000087,
    error_count: 0,
    span_type_counts: { chain: 1, llm: 1 },
  },
  graph: {
    nodes: [
      { id: "53f42f2472e44b3a", name: "native.prompt.trial", type: "chain" },
      { id: "9b1c4d8e0f317f3b", name: "gpt-4o", type: "llm" },
    ],
    edges: [{ from: "53f42f2472e44b3a", to: "9b1c4d8e0f317f3b" }],
  },
};

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ isLoading: false, data: mocks.trace }),
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({
  default: (props) => {
    mocks.headerProps(props);
    return null;
  },
}));
vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const open = (trace, props) => {
  mocks.trace = trace;
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId={TRACE_ID}
        open
        onClose={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );
};

describe("a trace kept with an experiment's result", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.headerProps.mockClear();
    mocks.spanPaneProps.mockClear();
  });

  it("shows its steps by name and opens the first of them", () => {
    open(RECORDED);
    expect(screen.getAllByText("native.prompt.trial")).not.toHaveLength(0);
    expect(screen.getAllByText("gpt-4o")).not.toHaveLength(0);
    expect(screen.queryByText("unnamed")).not.toBeInTheDocument();
    const pane = mocks.spanPaneProps.mock.lastCall[0];
    expect(pane.entry.observation_span).toMatchObject({
      name: "native.prompt.trial",
      input: { question: "France" },
      output: "Paris",
      latency_ms: 5120.5,
    });
  });

  it("is the model's step in the results drawer's trajectory", () => {
    const [step, ...more] = flattenTrace(RECORDED);
    expect(more).toEqual([]);
    expect(step).toMatchObject({
      name: "gpt-4o",
      model: "gpt-4o",
      output: "Paris",
      tokens: 12,
      cost: 0.000087,
    });
  });

  it("offers nothing that needs the trace in a project", () => {
    open(RECORDED);
    const header = mocks.headerProps.mock.lastCall[0];
    expect(header.onShare).toBeUndefined();
    expect(header.onOpenNewTab).toBeUndefined();
    // The download is made from what is on the page.
    expect(header.onDownload).toBeTypeOf("function");
    const pane = mocks.spanPaneProps.mock.lastCall[0];
    expect(pane.readOnly).toBe(true);
    expect(pane.onAction).toBeUndefined();
  });

  it("leaves a trace of a project as it was", () => {
    open(
      {
        ...RECORDED,
        trace: { ...RECORDED.trace, project: "project-1", metadata: {} },
      },
      { projectId: "project-1" },
    );
    const header = mocks.headerProps.mock.lastCall[0];
    expect(header.onShare).toBeTypeOf("function");
    expect(header.onOpenNewTab).toBeTypeOf("function");
    expect(mocks.spanPaneProps.mock.lastCall[0].readOnly).toBe(false);
  });
});
