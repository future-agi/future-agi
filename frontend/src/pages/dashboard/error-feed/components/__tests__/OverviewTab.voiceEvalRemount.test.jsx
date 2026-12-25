import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import OverviewTab from "../OverviewTab";
import { useErrorFeedStore } from "../../store";

const { mockOverview } = vi.hoisted(() => ({
  mockOverview: vi.fn(),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: (...args) => mockOverview(...args),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/api/shared-links", () => ({
  useSharedIssueTrace: () => ({ data: undefined, isLoading: false }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

vi.mock("apexcharts", () => ({
  default: vi.fn().mockImplementation(() => ({
    render: vi.fn(),
    destroy: vi.fn(),
  })),
}));

vi.mock("../VoiceEvalPanel", () => ({
  default: function MockVoiceEvalPanel({ trace }) {
    const [playing, setPlaying] = useState(false);
    return (
      <div data-testid="voice-eval-panel">
        <span data-testid="voice-trace-id">{trace?.id}</span>
        <span data-testid="voice-playing">{String(playing)}</span>
        <button type="button" onClick={() => setPlaying(true)}>
          Start playback
        </button>
      </div>
    );
  },
}));

describe("OverviewTab VoiceEvalPanel trace switch remount", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useErrorFeedStore.setState({ selectedTraceIdByCluster: {} });
    mockOverview.mockReturnValue({
      data: {
        representative_total: 2,
        events_over_time: [],
        representative_traces: [
          { id: "trace-voice-1", status: "fail", eval_score: 0.2 },
          { id: "trace-voice-2", status: "fail", eval_score: 0.4 },
        ],
      },
      isLoading: false,
    });
  });

  it("remounts VoiceEvalPanel with fresh state when switching representative traces", () => {
    render(
      <OverviewTab
        _error={{
          cluster_id: "cluster-voice-eval",
          project_id: "proj-voice-1",
          source: "eval",
          modality: "voice",
        }}
      />,
    );

    expect(screen.getByTestId("voice-trace-id")).toHaveTextContent(
      "trace-voice-1",
    );
    expect(screen.getByTestId("voice-playing")).toHaveTextContent("false");

    fireEvent.click(screen.getByRole("button", { name: "Start playback" }));
    expect(screen.getByTestId("voice-playing")).toHaveTextContent("true");

    act(() => {
      useErrorFeedStore
        .getState()
        .setSelectedTraceId("cluster-voice-eval", "trace-voice-2");
    });

    expect(screen.getByTestId("voice-trace-id")).toHaveTextContent(
      "trace-voice-2",
    );
    expect(screen.getByTestId("voice-playing")).toHaveTextContent("false");
  });
});
