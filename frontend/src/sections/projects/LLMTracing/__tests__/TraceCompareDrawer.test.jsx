import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  fireEvent,
  render as rtlRender,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import TraceCompareDrawer, {
  normalizeTracePayload,
  parseCompareTraceIds,
  parseCompareTraces,
  serializeCompareTraces,
} from "../TraceCompareDrawer";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: {
      getTrace: (id) => `/tracer/trace/${id}/`,
    },
  },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

function buildTraceDetailEnvelope({
  id,
  project = "proj-1",
  name,
  input,
  output,
  error = false,
  tags = [],
  durationMs = 400,
  totalTokens = 1200,
  promptTokens = 800,
  completionTokens = 400,
  totalCost = 0.012,
  errorCount = 0,
  rootStatus = "OK",
  model = "gpt-4o-mini",
  startTime = "2026-04-01T12:00:00Z",
  errorMessage = null,
}) {
  return {
    data: {
      status: true,
      result: {
        trace: {
          id,
          project,
          project_version: null,
          name,
          metadata: {},
          input,
          output,
          error,
          session: null,
          external_id: null,
          tags,
        },
        observation_spans: [
          {
            observation_span: {
              id: `${id}-root`,
              project,
              trace: id,
              parent_span_id: null,
              name: `${name} root`,
              observation_type: "agent",
              start_time: startTime,
              end_time: startTime,
              input,
              output,
              model: null,
              latency_ms: durationMs,
              prompt_tokens: 0,
              completion_tokens: 0,
              total_tokens: 0,
              cost: 0,
              status: rootStatus,
              status_message: errorCount > 0 && !errorMessage ? "Root error" : "",
              tags,
              metadata: {},
            },
            children: [
              {
                observation_span: {
                  id: `${id}-llm`,
                  project,
                  trace: id,
                  parent_span_id: `${id}-root`,
                  name: "llm-call",
                  observation_type: "llm",
                  start_time: startTime,
                  end_time: startTime,
                  input,
                  output,
                  model,
                  latency_ms: Math.round(durationMs * 0.8),
                  prompt_tokens: promptTokens,
                  completion_tokens: completionTokens,
                  total_tokens: totalTokens,
                  cost: totalCost,
                  status: errorCount > 0 ? "ERROR" : "OK",
                  status_message: errorMessage || "",
                  tags: [],
                  metadata: {},
                },
                children: [],
              },
            ],
          },
        ],
        summary: {
          total_spans: 2,
          total_duration_ms: durationMs,
          total_tokens: totalTokens,
          total_prompt_tokens: promptTokens,
          total_completion_tokens: completionTokens,
          total_cost: totalCost,
          error_count: errorCount,
          span_type_counts: { agent: 1, llm: 1 },
        },
        graph: { nodes: [], edges: [] },
      },
    },
  };
}

function renderWithQuery(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

describe("TraceCompareDrawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("parses unique trace ids and preserves distinct (projectId, traceId) entries", () => {
    expect(parseCompareTraceIds("t1, t2, t3")).toEqual(["t1", "t2"]);
    expect(parseCompareTraceIds("t1, t1")).toEqual(["t1"]);
    expect(parseCompareTraceIds("")).toEqual([]);

    const scoped = parseCompareTraces("proj-a:trace-dup,proj-b:trace-dup");
    expect(scoped).toEqual([
      { traceId: "trace-dup", projectId: "proj-a" },
      { traceId: "trace-dup", projectId: "proj-b" },
    ]);
    expect(serializeCompareTraces(scoped)).toBe(
      "proj-a:trace-dup,proj-b:trace-dup",
    );
    expect(parseCompareTraces("proj-a:trace-dup,proj-a:trace-dup")).toEqual([
      { traceId: "trace-dup", projectId: "proj-a" },
    ]);
  });

  it("unwraps real /tracer/trace/<id>/ envelopes and preserves flat-payload fallback", () => {
    const normalized = normalizeTracePayload(
      buildTraceDetailEnvelope({
        id: "trace-env",
        project: "proj-1",
        name: "Envelope Trace",
        input: "Prompt text",
        output: "Answer text",
        tags: ["prod", "v2"],
        durationMs: 650,
        totalTokens: 900,
        totalCost: null,
        errorCount: 0,
        model: "gpt-4o",
      }),
    );

    expect(normalized).toMatchObject({
      id: "trace-env",
      name: "Envelope Trace",
      input: "Prompt text",
      output: "Answer text",
      status: "OK",
      error: null,
      latency_ms: 650,
      total_tokens: 900,
      total_cost: null,
      model: "gpt-4o",
      timestamp: "2026-04-01T12:00:00Z",
      tags: ["prod", "v2"],
    });

    const flat = normalizeTracePayload({
      data: {
        result: {
          id: "trace-flat",
          name: "Flat Trace",
          latency: 250,
          total_tokens: 100,
          cost: 0.002,
          input: "in",
          output: "out",
          tags: ["legacy"],
        },
      },
    });
    expect(flat).toMatchObject({
      id: "trace-flat",
      name: "Flat Trace",
      latency: 250,
      total_tokens: 100,
      cost: 0.002,
      tags: ["legacy"],
    });
  });

  it("shows an empty state when fewer than two traces are provided", () => {
    renderWithQuery(
      <TraceCompareDrawer
        open
        traceIds={["trace-only"]}
        projectId="proj-1"
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId("trace-compare-empty")).toBeInTheDocument();
    expect(
      screen.getByText("Select two traces to compare"),
    ).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("loads and renders both traces from real backend envelopes with deltas and swap support", async () => {
    const onSwap = vi.fn();
    axios.get.mockImplementation((url) => {
      if (url.includes("trace-a")) {
        return Promise.resolve(
          buildTraceDetailEnvelope({
            id: "trace-a",
            name: "Checkout Flow A",
            input: "Hello A",
            output: "Response A",
            tags: ["prod", "v1"],
            durationMs: 400,
            totalTokens: 1200,
            totalCost: 0.012,
            errorCount: 0,
            model: "gpt-4o-mini",
          }),
        );
      }
      return Promise.resolve(
        buildTraceDetailEnvelope({
          id: "trace-b",
          name: "Checkout Flow B",
          input: "Hello B",
          output: "Response B",
          error: true,
          tags: ["canary"],
          durationMs: 900,
          totalTokens: 2500,
          totalCost: 0.025,
          errorCount: 1,
          rootStatus: "ERROR",
          model: "gpt-4o",
          errorMessage: "Timeout after 900ms",
        }),
      );
    });

    renderWithQuery(
      <TraceCompareDrawer
        open
        traceIds={["trace-a", "trace-b"]}
        projectId="proj-1"
        onClose={vi.fn()}
        onSwap={onSwap}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Checkout Flow A")).toBeInTheDocument();
      expect(screen.getByText("Checkout Flow B")).toBeInTheDocument();
    });

    expect(screen.getByText("trace-a")).toBeInTheDocument();
    expect(screen.getByText("trace-b")).toBeInTheDocument();
    expect(screen.getByText("Hello A")).toBeInTheDocument();
    expect(screen.getByText("Response B")).toBeInTheDocument();
    expect(screen.getByText("400ms")).toBeInTheDocument();
    expect(screen.getByText("900ms")).toBeInTheDocument();
    expect(screen.getByText("1,200")).toBeInTheDocument();
    expect(screen.getByText("2,500")).toBeInTheDocument();
    expect(screen.getByText("$0.012000")).toBeInTheDocument();
    expect(screen.getByText("$0.025000")).toBeInTheDocument();
    expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument();
    expect(screen.getByText("gpt-4o")).toBeInTheDocument();
    expect(screen.getByText("prod")).toBeInTheDocument();
    expect(screen.getByText("canary")).toBeInTheDocument();
    expect(screen.getByText("OK")).toBeInTheDocument();
    expect(screen.getByText("ERROR")).toBeInTheDocument();
    expect(screen.getByText("Timeout after 900ms")).toBeInTheDocument();
    expect(screen.getByTestId("trace-compare-summary")).toHaveTextContent(
      "+500ms",
    );
    expect(screen.getByTestId("trace-compare-summary")).toHaveTextContent(
      "+1,300",
    );
    expect(screen.getByTestId("trace-compare-summary")).toHaveTextContent(
      "+$0.013000",
    );

    fireEvent.click(screen.getByTestId("trace-compare-swap"));
    expect(onSwap).toHaveBeenCalledOnce();
  });

  it("sends each trace's own project_id when comparing the same trace_id across two projects in user mode", async () => {
    axios.get.mockImplementation((url, config) => {
      const pid = config?.params?.project_id;
      if (pid === "proj-alpha") {
        return Promise.resolve(
          buildTraceDetailEnvelope({
            id: "trace-shared",
            project: "proj-alpha",
            name: "Alpha Copy",
            input: "Alpha input",
            output: "Alpha output",
            durationMs: 300,
            totalTokens: 500,
            totalCost: 0.005,
            tags: ["alpha"],
          }),
        );
      }
      return Promise.resolve(
        buildTraceDetailEnvelope({
          id: "trace-shared",
          project: "proj-beta",
          name: "Beta Copy",
          input: "Beta input",
          output: "Beta output",
          durationMs: 750,
          totalTokens: 1100,
          totalCost: 0.011,
          tags: ["beta"],
        }),
      );
    });

    renderWithQuery(
      <TraceCompareDrawer
        open
        traces={[
          { traceId: "trace-shared", projectId: "proj-alpha" },
          { traceId: "trace-shared", projectId: "proj-beta" },
        ]}
        projectId={null}
        onClose={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Alpha Copy")).toBeInTheDocument();
      expect(screen.getByText("Beta Copy")).toBeInTheDocument();
    });

    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/trace/trace-shared/",
      expect.objectContaining({ params: { project_id: "proj-alpha" } }),
    );
    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/trace/trace-shared/",
      expect.objectContaining({ params: { project_id: "proj-beta" } }),
    );

    const colA = screen.getByTestId("trace-compare-column-trace-a");
    const colB = screen.getByTestId("trace-compare-column-trace-b");
    expect(within(colA).getByText("Project: proj-alpha")).toBeInTheDocument();
    expect(within(colA).getByText("Alpha input")).toBeInTheDocument();
    expect(within(colB).getByText("Project: proj-beta")).toBeInTheDocument();
    expect(within(colB).getByText("Beta output")).toBeInTheDocument();
  });

  it("renders a per-trace error with retry without blocking the other trace", async () => {
    let failFirst = true;
    axios.get.mockImplementation((url) => {
      if (url.includes("trace-a")) {
        return Promise.resolve(
          buildTraceDetailEnvelope({
            id: "trace-a",
            name: "Healthy Trace",
            durationMs: 200,
            input: "in-a",
            output: "out-a",
          }),
        );
      }
      if (failFirst) {
        failFirst = false;
        return Promise.reject(new Error("Network error"));
      }
      return Promise.resolve(
        buildTraceDetailEnvelope({
          id: "trace-b",
          name: "Recovered Trace",
          durationMs: 300,
          input: "in-b",
          output: "out-b",
        }),
      );
    });

    renderWithQuery(
      <TraceCompareDrawer
        open
        traceIds={["trace-a", "trace-b"]}
        projectId="proj-1"
        onClose={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Healthy Trace")).toBeInTheDocument();
      expect(
        screen.getByTestId("trace-compare-error-trace-b"),
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => {
      expect(screen.getByText("Recovered Trace")).toBeInTheDocument();
    });
  });

  describe("with a trace that came with only its first spans", () => {
    const partial = (options) => {
      const envelope = buildTraceDetailEnvelope(options);
      Object.assign(envelope.data.result, {
        spans_truncated: true,
        trace_span_count: 1205,
      });
      envelope.data.result.summary.total_spans = 1000;
      return envelope;
    };
    const compare = async (left, right) => {
      axios.get.mockImplementation((url) =>
        Promise.resolve(url.includes("trace-a") ? left : right),
      );
      renderWithQuery(
        <TraceCompareDrawer
          open
          traceIds={["trace-a", "trace-b"]}
          projectId="proj-1"
          onClose={vi.fn()}
        />,
      );
      await screen.findByText("Trace one");
      await screen.findByText("Trace two");
      return ["trace-a", "trace-b"].map((side) =>
        within(screen.getByTestId(`trace-compare-column-${side}`)),
      );
    };
    const whole = buildTraceDetailEnvelope({
      id: "trace-a",
      name: "Trace one",
    });

    it("says so on its side and shows no differences of partial totals", async () => {
      const [a, b] = await compare(
        whole,
        partial({ id: "trace-b", name: "Trace two", totalTokens: 9990 }),
      );
      const note = b.getByRole("note", { name: "Spans not shown" });
      expect(note).toHaveTextContent(
        "Showing the first 1,000 of 1,205 spans205 more are not shown, and the totals here leave them out. To see them, filter the span list by trace ID trace-b.",
      );
      expect(a.queryByRole("note")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("trace-compare-summary"),
      ).not.toBeInTheDocument();
      expect(
        screen.getByTestId("trace-compare-no-differences"),
      ).toHaveTextContent("No differences are shown");
    });

    it("does not call it OK, but still shows an error among its first spans", async () => {
      const [a, b] = await compare(
        partial({ id: "trace-a", name: "Trace one" }),
        partial({
          id: "trace-b",
          name: "Trace two",
          errorCount: 1,
          errorMessage: "Tool failed",
        }),
      );
      expect(a.queryByText("OK")).not.toBeInTheDocument();
      expect(b.getByText("ERROR")).toBeInTheDocument();
      expect(b.getByText("Tool failed")).toBeInTheDocument();
      expect(screen.getAllByRole("note")).toHaveLength(2);
    });
  });

  it("opens from a deep-link URL parameter and closes cleanly when cleared", async () => {
    axios.get.mockResolvedValue(
      buildTraceDetailEnvelope({
        id: "dl-1",
        name: "Deep Linked Trace",
        input: "hi",
        output: "ok",
      }),
    );

    function DeepLinkHarness() {
      const [params, setParams] = useSearchParams();
      const raw = params.get("compareTraces") || "";
      const entries = parseCompareTraces(raw, "proj-1");
      return (
        <TraceCompareDrawer
          open={Boolean(raw)}
          traces={entries}
          projectId="proj-1"
          onClose={() => {
            const next = new URLSearchParams(params);
            next.delete("compareTraces");
            setParams(next);
          }}
        />
      );
    }

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rtlRender(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={createTheme()}>
          <MemoryRouter
            initialEntries={[
              "/dashboard/observe/proj-1/llm-tracing?compareTraces=dl-1,dl-2",
            ]}
          >
            <DeepLinkHarness />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("trace-compare-drawer")).toBeInTheDocument();
    expect(screen.getAllByText("dl-1").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("dl-2").length).toBeGreaterThanOrEqual(1);

    fireEvent.click(screen.getByLabelText("Close trace comparison"));
    await waitFor(() => {
      expect(
        screen.queryByTestId("trace-compare-drawer"),
      ).not.toBeInTheDocument();
    });
  });
});
