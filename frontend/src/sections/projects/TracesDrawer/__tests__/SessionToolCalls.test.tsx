import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

// The trace-detail read (GET /tracer/trace/{id}/), keyed by trace id. A null
// trace id is a disabled read, as in the real hook (`enabled: !!traceId`).
const traceDetail = vi.hoisted(() => {
  const store = {
    results: new Map<string, unknown>(),
    loading: false,
    // A pending read that is paused (offline, or a cancelled first fetch):
    // react-query reports isLoading false, isSuccess false and no data.
    paused: false,
    error: false,
    refetch: vi.fn(),
  };
  const hook = vi.fn(
    (traceId: string | null, _options?: { projectId?: string }) => {
      const enabled = Boolean(traceId);
      const loading = enabled && store.loading;
      const paused = enabled && !loading && store.paused;
      const error = enabled && !loading && !paused && store.error;
      const success = enabled && !loading && !paused && !error;
      return {
        data: success && traceId ? store.results.get(traceId) : undefined,
        isLoading: loading,
        isError: error,
        isSuccess: success,
        refetch: store.refetch,
      };
    },
  );
  return { store, hook };
});
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: traceDetail.hook,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import SessionToolCalls from "../SessionToolCalls";

const TRACE = "tool-trace-1";

const TOOL_DETAIL = {
  observation_spans: [
    {
      observation_span: {
        id: "root",
        name: "agent",
        observation_type: "agent",
        start_time: "2026-12-01T10:00:00Z",
      },
      children: [
        {
          observation_span: {
            id: "span-send",
            name: "send_email",
            observation_type: "tool",
            start_time: "2026-12-01T10:00:02Z",
            input: { to: "customer" },
            output: null,
          },
          children: [],
        },
        {
          observation_span: {
            id: "span-lookup",
            name: "lookup_order",
            observation_type: "tool",
            start_time: "2026-12-01T10:00:01Z",
            input: { order_id: "o-1" },
            output: "shipped",
          },
          children: [],
        },
        {
          observation_span: {
            id: "span-notify",
            name: "notify_team",
            observation_type: "tool",
            start_time: "2026-12-01T10:00:03Z",
            input: { channel: "ops" },
            output: "",
          },
          children: [],
        },
      ],
    },
  ],
};

const NO_TOOL_DETAIL = {
  observation_spans: [
    {
      observation_span: {
        id: "root",
        name: "chat",
        observation_type: "llm",
        start_time: "2026-12-01T10:00:00Z",
        input: "hi",
        output: "hello",
      },
      children: [],
    },
  ],
};

beforeEach(() => {
  traceDetail.hook.mockClear();
  traceDetail.store.results.clear();
  traceDetail.store.loading = false;
  traceDetail.store.paused = false;
  traceDetail.store.error = false;
  traceDetail.store.refetch.mockReset();
});

const renderToolCalls = () =>
  render(<SessionToolCalls traceId={TRACE} projectId="p-1" />);
const toggle = () => screen.getByRole("button", { name: "Tool calls" });

describe("SessionToolCalls", () => {
  it("does not read the trace until expanded, then reads it with its project", () => {
    traceDetail.store.results.set(TRACE, NO_TOOL_DETAIL);
    renderToolCalls();
    expect(screen.getByTestId("session-tool-calls")).toHaveAttribute(
      "data-trace-id",
      TRACE,
    );
    expect(toggle()).toHaveAttribute("data-testid", "session-tool-calls-toggle");
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(traceDetail.hook.mock.calls.length).toBeGreaterThan(0);
    expect(traceDetail.hook.mock.calls.every(([id]) => id === null)).toBe(true);

    fireEvent.click(toggle());

    expect(toggle()).toHaveAttribute("aria-expanded", "true");
    expect(traceDetail.hook).toHaveBeenLastCalledWith(TRACE, {
      projectId: "p-1",
    });
  });

  it("says so when the trace has no tool spans", () => {
    traceDetail.store.results.set(TRACE, NO_TOOL_DETAIL);
    renderToolCalls();
    fireEvent.click(toggle());
    expect(screen.getByTestId("session-tool-calls-empty")).toHaveTextContent(
      "No tool calls in this trace",
    );
    expect(screen.queryByTestId("session-tool-calls-list")).toBeNull();
  });

  it("lists nested tool spans by start time, with a result card when there is output", () => {
    traceDetail.store.results.set(TRACE, TOOL_DETAIL);
    renderToolCalls();
    fireEvent.click(toggle());

    const list = screen.getByTestId("session-tool-calls-list");
    // Each tool card's header is a button named after the tool.
    expect(
      within(list).getByRole("button", { name: "lookup_order" }),
    ).toBeVisible();
    expect(
      within(list).getByRole("button", { name: "send_email" }),
    ).toBeVisible();
    expect(
      within(list).getByRole("button", { name: "notify_team" }),
    ).toBeVisible();
    const text = list.textContent ?? "";
    expect(text.indexOf("lookup_order")).toBeLessThan(text.indexOf("send_email"));
    expect(text.indexOf("send_email")).toBeLessThan(text.indexOf("notify_team"));
    // Only lookup_order has output. send_email's null output and
    // notify_team's empty-string output have no result card.
    expect(within(list).getAllByText("Tool result")).toHaveLength(1);
    expect(screen.queryByTestId("session-tool-calls-empty")).toBeNull();
  });

  it("shows the loader while the trace loads", () => {
    traceDetail.store.loading = true;
    renderToolCalls();
    expect(screen.queryByTestId("session-tool-calls-loading")).toBeNull();
    fireEvent.click(toggle());
    expect(screen.getByTestId("session-tool-calls-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("session-tool-calls-empty")).toBeNull();
  });

  it("keeps the loader, not the empty line, while a pending read is paused", () => {
    traceDetail.store.results.set(TRACE, NO_TOOL_DETAIL);
    traceDetail.store.paused = true;
    renderToolCalls();
    fireEvent.click(toggle());

    const { results } = traceDetail.hook.mock;
    const state = results[results.length - 1]?.value;
    expect(state).toMatchObject({
      isLoading: false,
      isSuccess: false,
      isError: false,
      data: undefined,
    });
    expect(screen.getByTestId("session-tool-calls-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("session-tool-calls-empty")).toBeNull();
    expect(screen.queryByText("No tool calls in this trace")).toBeNull();
    expect(screen.queryByTestId("session-tool-calls-error")).toBeNull();
  });

  it("says the read failed and offers Retry", () => {
    traceDetail.store.error = true;
    renderToolCalls();
    fireEvent.click(toggle());
    const error = screen.getByTestId("session-tool-calls-error");
    expect(error).toHaveTextContent("Couldn't load this trace's tool calls.");
    expect(screen.queryByTestId("session-tool-calls-empty")).toBeNull();
    fireEvent.click(within(error).getByRole("button", { name: "Retry" }));
    expect(traceDetail.store.refetch).toHaveBeenCalledTimes(1);
  });

  it("hides the body and stops reading when collapsed again", () => {
    traceDetail.store.results.set(TRACE, TOOL_DETAIL);
    renderToolCalls();
    fireEvent.click(toggle());
    expect(screen.getByTestId("session-tool-calls-list")).toBeInTheDocument();

    fireEvent.click(toggle());
    expect(toggle()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("session-tool-calls-list")).toBeNull();
    expect(traceDetail.hook).toHaveBeenLastCalledWith(null, {
      projectId: "p-1",
    });
  });
});
