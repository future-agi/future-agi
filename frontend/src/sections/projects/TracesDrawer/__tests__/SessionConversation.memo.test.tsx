import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import type { SessionTraceRow } from "../sessionModel";

const markdownRenderCounts = vi.hoisted(() => new Map<string, number>());

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
    isSuccess: false,
    status: "pending",
    refetch: vi.fn(),
  }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }: { text: string }) => {
    markdownRenderCounts.set(text, (markdownRenderCounts.get(text) ?? 0) + 1);
    return <div data-testid="cell-markdown">{text}</div>;
  },
}));

import SessionConversation from "../SessionConversation";

function makeRow(index: number): SessionTraceRow {
  return {
    trace_id: `trace-${index}`,
    input: `User turn ${index}`,
    output: `Agent turn ${index}`,
    system_metrics: {
      start_time: `2026-12-01T00:0${index}:00Z`,
      total_latency_ms: 100,
    },
  };
}

describe("SessionConversation turn memoization across appended pages", () => {
  beforeEach(() => {
    markdownRenderCounts.clear();
  });

  it("does not re-render markdown for already-loaded turns when a new page appends", () => {
    const row0 = makeRow(0);
    const row1 = makeRow(1);
    const row2 = makeRow(2);

    const baseProps = {
      loading: false,
      loaded: true,
      isFetchingNextPage: false,
      hasNextPage: true,
      loadingAll: false,
      onLoadAll: vi.fn(),
      error: false,
      onRetry: vi.fn(),
      projectId: "proj-1",
    };

    const { rerender } = render(
      <SessionConversation {...baseProps} traces={[row0, row1]} />,
    );

    expect(screen.getAllByTestId("cell-markdown")).toHaveLength(4);
    expect(markdownRenderCounts.get("User turn 0")).toBe(1);
    expect(markdownRenderCounts.get("Agent turn 0")).toBe(1);
    expect(markdownRenderCounts.get("User turn 1")).toBe(1);
    expect(markdownRenderCounts.get("Agent turn 1")).toBe(1);

    rerender(
      <SessionConversation {...baseProps} traces={[row0, row1, row2]} />,
    );

    expect(screen.getAllByTestId("cell-markdown")).toHaveLength(6);
    expect(markdownRenderCounts.get("User turn 0")).toBe(1);
    expect(markdownRenderCounts.get("Agent turn 0")).toBe(1);
    expect(markdownRenderCounts.get("User turn 1")).toBe(1);
    expect(markdownRenderCounts.get("Agent turn 1")).toBe(1);
    expect(markdownRenderCounts.get("User turn 2")).toBe(1);
    expect(markdownRenderCounts.get("Agent turn 2")).toBe(1);
  });
});
