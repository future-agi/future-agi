import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import OverviewTab, { isHostedVoiceProvider } from "../OverviewTab";
import { SharedIssueContext } from "../../sharedIssueContext";

const { mockOverview } = vi.hoisted(() => ({
  mockOverview: vi.fn(),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: (...args) => mockOverview(...args),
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

const BASE_OVERVIEW_DATA = {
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
};

beforeEach(() => {
  vi.clearAllMocks();
  mockOverview.mockReturnValue({
    data: BASE_OVERVIEW_DATA,
    isLoading: false,
  });
});

describe("isHostedVoiceProvider", () => {
  it("matches Retell and Vapi case-insensitively", () => {
    expect(isHostedVoiceProvider("retell")).toBe(true);
    expect(isHostedVoiceProvider("VAPI")).toBe(true);
    expect(isHostedVoiceProvider(" Retell ")).toBe(true);
  });

  it("returns false for code-based voice providers and empty values", () => {
    expect(isHostedVoiceProvider("livekit")).toBe(false);
    expect(isHostedVoiceProvider("others")).toBe(false);
    expect(isHostedVoiceProvider("eleven_labs")).toBe(false);
    expect(isHostedVoiceProvider(null)).toBe(false);
    expect(isHostedVoiceProvider(undefined)).toBe(false);
  });
});

describe("OverviewTab hosted voice graph visibility", () => {
  it.each(["retell", "vapi"])(
    "hides Agent Graph and Agent Path tabs for %s voice clusters",
    (provider) => {
      render(
        <OverviewTab
          _error={{
            cluster_id: `cluster-${provider}`,
            project_id: "proj-voice-1",
            source: "scanner",
            modality: "voice",
            voice_provider: provider,
          }}
        />,
      );

      expect(screen.queryByRole("tab", { name: /^Graph$/i })).not.toBeInTheDocument();
      expect(screen.queryByRole("tab", { name: /^Path$/i })).not.toBeInTheDocument();
      expect(screen.queryByRole("tab", { name: /^Steps$/i })).not.toBeInTheDocument();
    },
  );

  it.each(["livekit", "others"])(
    "keeps Steps, Graph, and Path tabs visible for %s voice clusters",
    (provider) => {
      render(
        <OverviewTab
          _error={{
            cluster_id: `cluster-${provider}`,
            project_id: "proj-voice-code",
            source: "scanner",
            modality: "voice",
            voice_provider: provider,
          }}
        />,
      );

      expect(screen.getByRole("tab", { name: /^Steps$/i })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: /^Graph$/i })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: /^Path$/i })).toBeInTheDocument();
    },
  );

  it("hides Graph and Path in shared-link mode for hosted voice clusters", () => {
    render(
      <SharedIssueContext.Provider
        value={{
          token: "tok-1",
          overview: { ...BASE_OVERVIEW_DATA, voice_provider: "retell" },
        }}
      >
        <OverviewTab
          _error={{
            cluster_id: "cluster-shared-retell",
            project_id: "proj-voice-1",
            source: "scanner",
            modality: "voice",
            voice_provider: "retell",
          }}
        />
      </SharedIssueContext.Provider>,
    );

    expect(screen.queryByRole("tab", { name: /^Graph$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /^Path$/i })).not.toBeInTheDocument();
  });

  it("keeps Steps, Graph, and Path tabs visible for text clusters", () => {
    render(
      <OverviewTab
        _error={{
          cluster_id: "cluster-text",
          project_id: "proj-text-1",
          source: "scanner",
          modality: "text",
          voice_provider: null,
        }}
      />,
    );

    expect(screen.getByRole("tab", { name: /^Steps$/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Graph$/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Path$/i })).toBeInTheDocument();
  });
});
