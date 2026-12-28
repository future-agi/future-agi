import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import OverviewTab, { isHostedVoiceProvider } from "../OverviewTab";
import { SharedIssueContext } from "../../sharedIssueContext";

const { mockOverview, drawerProps } = vi.hoisted(() => ({
  mockOverview: vi.fn(),
  drawerProps: vi.fn(),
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
  default: (props) => {
    drawerProps(props);
    return null;
  },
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
            label: "SYMPTOM",
            text: "I cannot find that booking.",
            span: "span-1",
            status: "neutral",
            isFailure: false,
            raw: "…excerpt…",
            evidence_id: null,
            role: "symptom",
            operation: null,
            input_preview: null,
            output_preview: null,
            io_source: null,
            meta: null,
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

describe("OverviewTab trace reel steps", () => {
  const CODE_VOICE_ERROR = {
    cluster_id: "cluster-reel-1",
    project_id: "proj-voice-code",
    source: "scanner",
    modality: "voice",
    voice_provider: "livekit",
  };

  const makeOverview = (failReel, passReel = []) => ({
    ...BASE_OVERVIEW_DATA,
    representative_traces: [
      {
        ...BASE_OVERVIEW_DATA.representative_traces[0],
        evidence: {
          input: "Hi, I need help with my reservation",
          fail_reel: failReel,
          pass_reel: passReel,
        },
      },
    ],
  });

  it("shows Inspect for a fail-reel step with span and opens the drawer at that span", () => {
    render(<OverviewTab _error={CODE_VOICE_ERROR} />);

    const inspectBtn = screen.getByRole("button", { name: /Inspect →/i });
    fireEvent.click(inspectBtn);

    expect(drawerProps).toHaveBeenCalledWith(
      expect.objectContaining({
        open: true,
        initialSpanId: "span-1",
      }),
    );
  });

  it("does not show Inspect for a fail-reel step with span null", () => {
    mockOverview.mockReturnValue({
      data: makeOverview([
        {
          label: "KEY MOMENT",
          text: "No span attached.",
          span: null,
          status: "neutral",
          isFailure: false,
          raw: null,
          meta: null,
        },
      ]),
      isLoading: false,
    });

    render(<OverviewTab _error={CODE_VOICE_ERROR} />);

    expect(screen.getByText("No span attached.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Inspect →/i })).toBeNull();
  });

  it("does not show Inspect in the pass column in split view", () => {
    mockOverview.mockReturnValue({
      data: makeOverview(
        [
          {
            label: "SYMPTOM",
            text: "Booking missing.",
            span: null,
            status: "fail",
            isFailure: true,
            raw: null,
            meta: null,
          },
        ],
        [
          {
            label: "PASS",
            text: "Booking found.",
            span: "span-9",
            status: "pass",
            isFailure: false,
            raw: null,
            meta: null,
          },
        ],
      ),
      isLoading: false,
    });

    render(<OverviewTab _error={CODE_VOICE_ERROR} />);
    fireEvent.click(screen.getByRole("button", { name: /^Split$/i }));

    expect(screen.getByText("Booking found.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Inspect →/i })).toBeNull();
  });

  it("renders duplicate-span fail-reel steps without duplicate-key warnings", () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    mockOverview.mockReturnValue({
      data: makeOverview([
        {
          label: "ORIGIN",
          text: "First finding on span-1.",
          span: "span-1",
          status: "warning",
          isFailure: false,
          role: "origin",
          raw: null,
          meta: null,
        },
        {
          label: "SYMPTOM",
          text: "Second finding on span-1.",
          span: "span-1",
          status: "fail",
          isFailure: true,
          role: "symptom",
          raw: null,
          meta: null,
        },
      ]),
      isLoading: false,
    });

    try {
      render(<OverviewTab _error={CODE_VOICE_ERROR} />);
      expect(screen.getByText("First finding on span-1.")).toBeInTheDocument();
      expect(screen.getByText("Second finding on span-1.")).toBeInTheDocument();
      const keyWarnings = errorSpy.mock.calls.filter((args) =>
        String(args[0] ?? "").includes("same key"),
      );
      expect(keyWarnings).toHaveLength(0);
    } finally {
      errorSpy.mockRestore();
    }
  });

  it("toggles the cited excerpt and shows raw text", () => {
    render(<OverviewTab _error={CODE_VOICE_ERROR} />);

    expect(screen.queryByText("…excerpt…")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Show cited excerpt/i }));
    expect(screen.getByText("…excerpt…")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Hide cited excerpt/i }));
    expect(screen.queryByText("…excerpt…")).toBeNull();
  });
});
