/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { tipText } from "src/sections/common/Values/tipText";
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
    data: { name: "Support assistant", source: "api" },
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

const listEnvelope = (rows) => ({
  data: {
    status: true,
    result: {
      table: rows,
      metadata: { total_rows: rows.length, has_more: false, next_cursor: null },
      config: [],
    },
  },
});

const renderPreview = (rowType = "traces") => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function Harness() {
    const { control } = useForm({
      defaultValues: {
        filters: [],
        startDate: null,
        endDate: null,
        rowType,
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

// The value container immediately beside a field label in RowDetailTable.
const valueCellOf = (label) =>
  screen.getByText(label, { exact: true }).nextElementSibling;

const plainValueOf = (label) =>
  valueCellOf(label)?.querySelector('[data-testid="row-plain-value"]') ?? null;

describe("TaskLivePreview — token totals and readable JSON cells", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it("rolls up child span prompt tokens on a trace row whose root reports zero", async () => {
    axiosGetMock.mockImplementation(async (url) => {
      if (url === "/tracer/observe-project-traces/") {
        return listEnvelope([{ trace_id: "trace-1", project_id: PROJECT_ID }]);
      }
      if (url === "/tracer/trace/trace-1/") {
        return {
          data: {
            status: true,
            result: {
              trace: {
                id: "trace-1",
                project_id: PROJECT_ID,
                prompt_tokens: 0,
                completion_tokens: 0,
                total_tokens: 0,
              },
              observation_spans: [
                {
                  observation_span: {
                    id: "root-1",
                    name: "agent run",
                    observation_type: "agent",
                    prompt_tokens: 0,
                    completion_tokens: 0,
                    total_tokens: 0,
                  },
                  children: [
                    {
                      observation_span: {
                        id: "llm-1",
                        name: "classify",
                        observation_type: "llm",
                        prompt_tokens: 60,
                        completion_tokens: 20,
                        total_tokens: 80,
                      },
                      children: [],
                    },
                    {
                      observation_span: {
                        id: "llm-2",
                        name: "reply",
                        observation_type: "llm",
                        prompt_tokens: 65,
                        completion_tokens: 25,
                        total_tokens: 90,
                      },
                      children: [],
                    },
                  ],
                },
              ],
              summary: { total_spans: 3, total_tokens: 170 },
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderPreview("traces");

    await screen.findByText("Prompt tokens", { exact: true });
    expect(plainValueOf("Prompt tokens")).toHaveTextContent("125");
    expect(plainValueOf("Prompt tokens")).toHaveAttribute("title", "125");
    expect(plainValueOf("Completion tokens")).toHaveTextContent("45");
    expect(plainValueOf("Tokens")).toHaveTextContent(
      "170 tokens (125 in, 45 out)",
    );
    expect(plainValueOf("Tokens")).toHaveAttribute("title", "170");
  });

  it("does not preview a trace that came with only its first spans", async () => {
    axiosGetMock.mockImplementation(async (url) => {
      if (url === "/tracer/observe-project-traces/") {
        return listEnvelope([
          { trace_id: "trace-big", project_id: PROJECT_ID },
        ]);
      }
      if (url === "/tracer/trace/trace-big/") {
        return {
          data: {
            status: true,
            result: {
              trace: { id: "trace-big", project_id: PROJECT_ID },
              observation_spans: [
                {
                  observation_span: {
                    id: "root-big",
                    name: "agent run",
                    observation_type: "agent",
                    total_tokens: 170,
                  },
                  children: [],
                },
              ],
              spans_truncated: true,
              trace_span_count: 1503,
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderPreview("traces");

    expect(
      await screen.findByText(/could not load|couldn't load/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("170 tokens")).not.toBeInTheDocument();
  });

  it("uses a root span's own totals without summing descendant spans again", async () => {
    axiosGetMock.mockImplementation(async (url) => {
      if (url === "/tracer/observe-project-traces/") {
        return listEnvelope([{ trace_id: "trace-3", project_id: PROJECT_ID }]);
      }
      if (url === "/tracer/trace/trace-3/") {
        return {
          data: {
            status: true,
            result: {
              trace: {
                id: "trace-3",
                project_id: PROJECT_ID,
              },
              observation_spans: [
                {
                  observation_span: {
                    id: "root-3",
                    name: "agent run",
                    observation_type: "agent",
                    prompt_tokens: 125,
                    completion_tokens: 45,
                    total_tokens: 170,
                  },
                  children: [
                    {
                      observation_span: {
                        id: "llm-1",
                        name: "reply",
                        observation_type: "llm",
                        prompt_tokens: 125,
                        completion_tokens: 45,
                        total_tokens: 170,
                      },
                      children: [],
                    },
                  ],
                },
              ],
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderPreview("traces");

    await screen.findByText("Prompt tokens", { exact: true });
    expect(plainValueOf("Prompt tokens")).toHaveTextContent("125");
    expect(plainValueOf("Tokens")).toHaveTextContent(
      "170 tokens (125 in, 45 out)",
    );
  });

  it("shows the empty marker instead of zero when a root span omits prompt tokens", async () => {
    axiosGetMock.mockImplementation(async (url) => {
      if (url === "/tracer/observe-project-traces/") {
        return listEnvelope([
          { trace_id: "trace-no-prompt", project_id: PROJECT_ID },
        ]);
      }
      if (url === "/tracer/trace/trace-no-prompt/") {
        return {
          data: {
            status: true,
            result: {
              trace: {
                id: "trace-no-prompt",
                project_id: PROJECT_ID,
                prompt_tokens: 0,
                completion_tokens: 0,
                total_tokens: 0,
              },
              observation_spans: [
                {
                  observation_span: {
                    id: "root-np",
                    name: "completion call",
                    observation_type: "llm",
                    completion_tokens: 80,
                    total_tokens: 80,
                  },
                  children: [],
                },
              ],
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderPreview("traces");

    await screen.findByText("Prompt tokens", { exact: true });
    const promptCell = valueCellOf("Prompt tokens");
    expect(promptCell).toHaveTextContent("—");
    expect(promptCell).not.toHaveTextContent("0");
    expect(plainValueOf("Completion tokens")).toHaveTextContent("80");
    expect(plainValueOf("Tokens")).toHaveTextContent("80 tokens");
  });

  it("replaces a wrapper zero with the empty marker when a rolled-up token field is absent", async () => {
    axiosGetMock.mockImplementation(async (url) => {
      if (url === "/tracer/observe-project-traces/") {
        return listEnvelope([
          { trace_id: "trace-partial", project_id: PROJECT_ID },
        ]);
      }
      if (url === "/tracer/trace/trace-partial/") {
        return {
          data: {
            status: true,
            result: {
              trace: {
                id: "trace-partial",
                project_id: PROJECT_ID,
                prompt_tokens: 0,
                completion_tokens: 0,
                total_tokens: 0,
              },
              observation_spans: [
                {
                  observation_span: {
                    id: "root-p",
                    observation_type: "agent",
                    prompt_tokens: 0,
                    completion_tokens: 0,
                    total_tokens: 0,
                  },
                  children: [
                    {
                      observation_span: {
                        id: "llm-p",
                        observation_type: "llm",
                        prompt_tokens: 125,
                        completion_tokens: null,
                        total_tokens: 125,
                      },
                      children: [],
                    },
                  ],
                },
              ],
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderPreview("traces");

    await screen.findByText("Prompt tokens", { exact: true });
    expect(plainValueOf("Prompt tokens")).toHaveTextContent("125");
    const completionCell = valueCellOf("Completion tokens");
    expect(completionCell).toHaveTextContent("—");
    expect(completionCell).not.toHaveTextContent("0");
  });

  it("renders JSON string cells as readable text with formatted JSON in the title", async () => {
    const chatInput = JSON.stringify([
      { role: "system", content: "Be concise." },
      { role: "user", content: "What is the refund window?" },
    ]);
    const chatOutput = JSON.stringify({
      role: "assistant",
      content: "Returns are accepted within 30 days.",
    });
    const meta = JSON.stringify({
      environment: "production",
      tier: "enterprise",
    });
    const rawParams = '{"temperature":0.2,"top_p":0.9}';

    const spanRow = {
      span_id: "span-json-1",
      trace_id: "trace-json-1",
      project_id: PROJECT_ID,
      start_time: "2026-11-25T10:00:00.000000Z",
      observation_type: "LLM",
      service_name: "support-service",
      _version: "1",
    };

    axiosGetMock.mockImplementation(async (url) => {
      if (url === "/tracer/observe-project-spans/") {
        return listEnvelope([spanRow]);
      }
      if (url === "/tracer/span/span-json-1/") {
        return {
          data: {
            status: true,
            result: {
              observation_span: {
                ...spanRow,
                id: spanRow.span_id,
                input: chatInput,
                output: chatOutput,
                metadata: meta,
                span_attributes: {
                  "llm.invocation_parameters": rawParams,
                  "attrs.empty_obj": "{}",
                  "attrs.empty_arr": "[]",
                },
              },
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderPreview("spans");

    await screen.findByText("Input", { exact: true });

    const inputVal = plainValueOf("Input");
    expect(inputVal).toHaveTextContent("What is the refund window?");
    expect(inputVal.textContent).not.toContain("{");
    expect(inputVal).toHaveAttribute("title", tipText(chatInput));

    const outputVal = plainValueOf("Output");
    expect(outputVal).toHaveTextContent("Returns are accepted within 30 days.");
    expect(outputVal.textContent).not.toContain("{");
    expect(outputVal).toHaveAttribute("title", tipText(chatOutput));

    const metaVal = plainValueOf("Metadata");
    expect(metaVal).toHaveTextContent("environment: production, tier: enterprise");
    expect(metaVal.textContent).not.toContain("{");
    expect(metaVal).toHaveAttribute("title", tipText(meta));

    const attrVal = plainValueOf("llm.invocation_parameters");
    expect(attrVal).toHaveTextContent("temperature: 0.2, top_p: 0.9");
    expect(attrVal.textContent).not.toContain("{");
    expect(attrVal).toHaveAttribute("title", tipText(rawParams));

    expect(plainValueOf("attrs.empty_obj")).toHaveTextContent("{}");
    expect(plainValueOf("attrs.empty_arr")).toHaveTextContent("[]");
  });
});
