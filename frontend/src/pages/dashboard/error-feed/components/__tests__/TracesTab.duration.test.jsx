import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { useErrorFeedTraces } from "src/api/errorFeed/error-feed";
import TracesTab from "../TracesTab";

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedTraces: vi.fn(),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: { source: "observe" } }),
}));
vi.mock("src/sections/agents/helper", () => ({
  useVoiceCallDetail: () => ({ data: undefined, isFetching: false }),
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));
vi.mock("src/components/VoiceDetailDrawerV2/VoiceDetailDrawerV2", () => ({
  default: () => null,
}));

const mockTraces = (traces, aggregates = {}) =>
  useErrorFeedTraces.mockReturnValue({
    isLoading: false,
    data: {
      total: traces.length,
      traces,
      aggregates: {
        total_traces: traces.length,
        avg_score: 0,
        avg_turns: 0,
        p50_latency: 0,
        p95_latency: 0,
        ...aggregates,
      },
    },
  });

const error = { cluster_id: "cluster-1", project_id: "project-1" };

describe("Error feed TracesTab duration and score", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows a voice-call length as minutes and seconds, not raw milliseconds", () => {
    mockTraces([{ id: "t1", input: "My name is Elena", latency_ms: 139833 }]);
    render(<TracesTab error={error} />);

    const cell = screen.getByTestId("cell-latency_ms");
    expect(cell).toHaveTextContent("2m 20s");
    expect(cell).not.toHaveTextContent("ms");
  });

  it("keeps sub-second and sub-minute durations in their natural unit", () => {
    mockTraces([
      { id: "fast", latency_ms: 850 },
      { id: "mid", latency_ms: 12400 },
    ]);
    render(<TracesTab error={error} />);

    const cells = screen.getAllByTestId("cell-latency_ms");
    expect(cells.map((c) => c.textContent)).toEqual(["850ms", "12.4s"]);
  });

  it("shows a dash when the trace has no duration", () => {
    mockTraces([{ id: "t1", latency_ms: null }]);
    render(<TracesTab error={error} />);

    expect(screen.getByTestId("cell-latency_ms")).toHaveTextContent("—");
  });

  it("formats the P50/P95 cards with the same unit as the Duration column", () => {
    mockTraces([{ id: "t1", latency_ms: 139833 }], {
      p50_latency: 139833,
      p95_latency: 139833,
    });
    render(<TracesTab error={error} />);

    const p50Card = screen.getByText("P50 duration").parentElement;
    const p95Card = screen.getByText("P95 duration").parentElement;
    expect(within(p50Card).getByText("2m 20s")).toBeInTheDocument();
    expect(within(p95Card).getByText("2m 20s")).toBeInTheDocument();
  });

  it("shows a dash in the P50/P95 cards when no trace has a duration", () => {
    mockTraces([{ id: "t1", latency_ms: null }]);
    render(<TracesTab error={error} />);

    for (const label of ["P50 duration", "P95 duration"]) {
      const card = screen.getByText(label).parentElement;
      expect(within(card).getByText("—")).toBeInTheDocument();
    }
  });

  it("renders the backend score column without unbacked columns", () => {
    mockTraces([{ id: "t1", input: "Refund order", score: 0.42, latency_ms: 500 }]);
    render(<TracesTab error={error} />);

    expect(screen.getByText("Score")).toBeInTheDocument();
    expect(screen.getByText("42%")).toBeInTheDocument();
    expect(screen.queryByText("Why linked")).not.toBeInTheDocument();
    expect(screen.queryByText("Matched cluster signature")).not.toBeInTheDocument();
  });
});
