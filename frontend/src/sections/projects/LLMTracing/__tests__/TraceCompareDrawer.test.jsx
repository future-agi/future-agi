import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render as rtlRender, screen, waitFor } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import TraceCompareDrawer, { parseCompareTraceIds } from "../TraceCompareDrawer";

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

  it("parses unique trace ids up to two entries", () => {
    expect(parseCompareTraceIds("t1, t2, t3")).toEqual(["t1", "t2"]);
    expect(parseCompareTraceIds("t1, t1")).toEqual(["t1"]);
    expect(parseCompareTraceIds("")).toEqual([]);
  });

  it("shows an empty state when fewer than two traces are provided", () => {
    const onClose = vi.fn();
    renderWithQuery(
      <TraceCompareDrawer
        open
        traceIds={["trace-only-one"]}
        projectId="proj-1"
        onClose={onClose}
      />,
    );

    expect(screen.getByTestId("trace-compare-empty")).toBeInTheDocument();
    expect(screen.getByText("Select two traces to compare")).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText("Back to traces"));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("shows loading skeletons while traces are in flight", () => {
    axios.get.mockImplementation(() => new Promise(() => {}));

    renderWithQuery(
      <TraceCompareDrawer
        open
        traceIds={["trace-a", "trace-b"]}
        projectId="proj-1"
        onClose={vi.fn()}
      />,
    );

    expect(
      screen.getByTestId("trace-compare-loading-trace-a"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("trace-compare-loading-trace-b"),
    ).toBeInTheDocument();
  });

  it("renders aligned side-by-side trace fields and metric deltas, and swaps sides", async () => {
    axios.get.mockImplementation((url) => {
      if (url.includes("trace-a")) {
        return Promise.resolve({
          data: {
            result: {
              id: "trace-a",
              name: "Checkout Flow A",
              status: "ok",
              latency: 400,
              total_tokens: 150,
              cost: 0.0012,
              model: "gpt-4o-mini",
              timestamp: "2026-12-18T01:00:00Z",
              input: "Hello A",
              output: "Response A",
              tags: ["prod", "v1"],
            },
          },
        });
      }
      return Promise.resolve({
        data: {
          result: {
            id: "trace-b",
            name: "Checkout Flow B",
            status: "error",
            latency: 900,
            total_tokens: 250,
            cost: 0.0032,
            model: "gpt-4o",
            timestamp: "2026-12-18T01:05:00Z",
            input: "Hello B",
            output: "Response B",
            tags: ["canary"],
            error: "Timeout after 900ms",
          },
        },
      });
    });

    const onSwap = vi.fn();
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
    expect(screen.getByText("Timeout after 900ms")).toBeInTheDocument();
    expect(screen.getByTestId("trace-compare-summary")).toHaveTextContent(
      "+500ms",
    );

    fireEvent.click(screen.getByTestId("trace-compare-swap"));
    expect(onSwap).toHaveBeenCalledOnce();
  });

  it("renders a per-trace error with retry without blocking the other trace", async () => {
    let failFirst = true;
    axios.get.mockImplementation((url) => {
      if (url.includes("trace-a")) {
        return Promise.resolve({
          data: {
            result: {
              id: "trace-a",
              name: "Healthy Trace",
              latency: 200,
              input: "in-a",
              output: "out-a",
            },
          },
        });
      }
      if (failFirst) {
        failFirst = false;
        return Promise.reject(new Error("Network error"));
      }
      return Promise.resolve({
        data: {
          result: {
            id: "trace-b",
            name: "Recovered Trace",
            latency: 300,
            input: "in-b",
            output: "out-b",
          },
        },
      });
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

  it("opens from a deep-link URL parameter and closes cleanly when cleared", async () => {
    axios.get.mockResolvedValue({
      data: {
        result: { name: "Deep Linked Trace", input: "hi", output: "ok" },
      },
    });

    function DeepLinkHarness() {
      const [params, setParams] = useSearchParams();
      const raw = params.get("compareTraces") || "";
      const ids = parseCompareTraceIds(raw);
      return (
        <TraceCompareDrawer
          open={Boolean(raw)}
          traceIds={ids}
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
