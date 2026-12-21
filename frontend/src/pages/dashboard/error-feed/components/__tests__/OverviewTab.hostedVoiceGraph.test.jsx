import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import OverviewTab, { isHostedVoiceProvider } from "../OverviewTab";

const { mockOverview, mockVoiceDetail } = vi.hoisted(() => ({
  mockOverview: vi.fn(),
  mockVoiceDetail: vi.fn(),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: (...args) => mockOverview(...args),
}));

vi.mock("src/sections/agents/helper", () => ({
  useVoiceCallDetail: (...args) => mockVoiceDetail(...args),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined, isLoading: false, isError: false }),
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

const BASE_OVERVIEW = {
  data: {
    representative_total: 1,
    events_over_time: [],
    representative_traces: [
      {
        id: "trace-voice-1",
        status: "fail",
        evidence: {
          input: "Hi, I need help with my reservation",
          fail_reel: [
            {
              span_id: "span-1",
              role: "assistant",
              label: "Assistant",
              text: "I cannot find that booking.",
            },
          ],
          pass_reel: [],
        },
        summary: { turns: 2 },
      },
    ],
  },
  isLoading: false,
};

beforeEach(() => {
  vi.clearAllMocks();
  mockOverview.mockReturnValue(BASE_OVERVIEW);
  mockVoiceDetail.mockReturnValue({ data: undefined, isFetching: false });
});

describe("isHostedVoiceProvider", () => {
  it("matches Retell and Vapi case-insensitively across provider sources", () => {
    expect(isHostedVoiceProvider({ provider: "retell" })).toBe(true);
    expect(isHostedVoiceProvider({ provider: "VAPI" })).toBe(true);
    expect(
      isHostedVoiceProvider({ observation_span: [{ provider: "Retell" }] }),
    ).toBe(true);
    expect(isHostedVoiceProvider(null, { provider: "vapi" })).toBe(true);
    expect(isHostedVoiceProvider(null, null, { voice_provider: "retell" })).toBe(
      true,
    );
  });

  it("returns false for non-Retell/Vapi providers and standard traces", () => {
    expect(isHostedVoiceProvider({ provider: "livekit" })).toBe(false);
    expect(isHostedVoiceProvider({ provider: "openai" })).toBe(false);
    expect(isHostedVoiceProvider(null, null, null)).toBe(false);
  });
});

describe("OverviewTab hosted voice graph visibility", () => {
  it.each(["retell", "vapi"])(
    "hides Agent Graph and Agent Path tabs for %s voice calls",
    (provider) => {
      mockVoiceDetail.mockReturnValue({
        data: { observation_span: [{ provider }] },
        isFetching: false,
      });

      render(
        <OverviewTab
          _error={{
            cluster_id: `cluster-${provider}`,
            project_id: "proj-1",
            source: "scanner",
            modality: "voice",
          }}
        />,
      );

      expect(screen.queryByRole("tab", { name: "Graph" })).not.toBeInTheDocument();
      expect(screen.queryByRole("tab", { name: "Path" })).not.toBeInTheDocument();
    },
  );

  it("keeps Steps, Graph, and Path tabs visible for non-Retell/Vapi traces", () => {
    mockVoiceDetail.mockReturnValue({
      data: { observation_span: [{ provider: "livekit" }] },
      isFetching: false,
    });

    render(
      <OverviewTab
        _error={{
          cluster_id: "cluster-livekit",
          project_id: "proj-1",
          source: "scanner",
          modality: "voice",
        }}
      />,
    );

    expect(screen.getByRole("tab", { name: "Steps" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Graph" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Path" })).toBeInTheDocument();
  });

  it("keeps Steps, Graph, and Path tabs visible for standard text agent traces", () => {
    render(
      <OverviewTab
        _error={{
          cluster_id: "cluster-text",
          project_id: "proj-1",
          source: "scanner",
          modality: "text",
        }}
      />,
    );

    expect(screen.getByRole("tab", { name: "Steps" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Graph" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Path" })).toBeInTheDocument();
  });
});
