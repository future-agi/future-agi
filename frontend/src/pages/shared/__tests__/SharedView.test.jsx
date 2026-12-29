/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import SharedView from "../SharedView";

const mocks = vi.hoisted(() => ({
  useResolveSharedLink: vi.fn(),
  spanPaneProps: vi.fn(),
  // Overrides laid over the real auth context (no provider: signed out).
  auth: null,
}));

vi.mock("src/auth/hooks", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAuthContext: () => {
      const context = actual.useAuthContext();
      return mocks.auth ? { ...context, ...mocks.auth } : context;
    },
  };
});

beforeEach(() => {
  mocks.auth = null;
});

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useParams: () => ({ token: "share-token" }),
  };
});

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));

vi.mock("src/api/shared-links", () => ({
  useResolveSharedLink: mocks.useResolveSharedLink,
}));

vi.mock("src/pages/dashboard/error-feed/ErrorFeedDetailView", async () => {
  const { useSharedIssue } = await import(
    "src/pages/dashboard/error-feed/sharedIssueContext"
  );
  return {
    default: function MockIssuePage() {
      const shared = useSharedIssue();
      return (
        <div data-testid="issue-page" data-token={shared?.token}>
          {shared?.issue?.row?.error?.name}
        </div>
      );
    },
  };
});

vi.mock("src/components/traceDetail/TraceTreeV2", () => ({
  default: ({ onSelectSpan }) => (
    <button type="button" onClick={() => onSelectSpan("span-1")}>
      trace tree
    </button>
  ),
}));

vi.mock("src/components/traceDetail/SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return <div>span detail</div>;
  },
}));

vi.mock("src/components/VoiceDetailDrawerV2/CallDetailsBar", () => ({
  default: ({ data }) => (
    <div data-testid="call-details-bar" data-module={data?.module}>
      {data?.status}
    </div>
  ),
}));

vi.mock("src/components/VoiceDetailDrawerV2/VoiceAudioBridge", () => ({
  default: ({ data }) => (
    <div data-testid="voice-audio">{data?.recordings?.stereo}</div>
  ),
}));

vi.mock("src/components/VoiceDetailDrawerV2/TranscriptView", () => ({
  default: ({ transcript, customerName, participants = [], hasCustomer }) => (
    <div
      data-testid="voice-transcript"
      data-customer={customerName}
      data-participants={participants.map((one) => one.name).join(",")}
      data-has-customer={String(hasCustomer)}
    >
      {transcript.map((turn) => turn.content).join("|")}
    </div>
  ),
}));

describe("SharedView dashboard rendering", () => {
  beforeEach(() => {
    mocks.useResolveSharedLink.mockReset();
  });

  it("renders a resolved dashboard share as a read-only dashboard summary", () => {
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "dashboard",
        resource_id: "dashboard-1234567890",
        data: {
          id: "dashboard-1234567890",
          name: "Production latency",
          description: "Live latency dashboard",
          widget_count: 1,
          widgets: [
            {
              id: "widget-1",
              name: "Latency p95",
              description: "P95 response time",
              width: 6,
              height: 4,
              query_config: {
                time_range: { preset: "7D" },
                metrics: [
                  {
                    name: "latency",
                    display_name: "Latency",
                    aggregation: "p95",
                    type: "system_metric",
                  },
                ],
              },
              chart_config: { chart_type: "line" },
            },
          ],
        },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("Shared dashboard")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Production latency" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Live latency dashboard")).toBeInTheDocument();
    expect(screen.getByText("1 widget")).toBeInTheDocument();
    expect(screen.getByText("Latency p95")).toBeInTheDocument();
    expect(screen.getByText("P95 response time")).toBeInTheDocument();
    expect(screen.getByText("line")).toBeInTheDocument();
    expect(screen.getByText("7D")).toBeInTheDocument();
    expect(screen.getByText("p95 Latency")).toBeInTheDocument();
  });

  it("omits dashboard resource_id from the header and renders widgets without widget.id", () => {
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "dashboard",
        resource_id: "dashboard-9999999999",
        data: {
          name: "Public Overview",
          description: "No internal ids shown",
          widget_count: 2,
          widgets: [
            {
              name: "Error rate",
              description: "Errors per minute",
              width: 6,
              height: 4,
              query_config: { time_range: { preset: "24H" }, metrics: [] },
              chart_config: { chart_type: "bar" },
            },
            {
              name: "Request volume",
              description: "Requests per minute",
              width: 6,
              height: 4,
              query_config: { time_range: { preset: "24H" }, metrics: [] },
              chart_config: { chart_type: "line" },
            },
          ],
        },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("Shared dashboard")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Public Overview" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Error rate")).toBeInTheDocument();
    expect(screen.getByText("Request volume")).toBeInTheDocument();
    expect(screen.queryByText("dashboard-9999999999")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Copy ID" }),
    ).not.toBeInTheDocument();
  });

  it("renders a resolved project share with an open project action for signed-in viewers", () => {
    mocks.auth = { authenticated: true, loading: false };
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "project",
        resource_id: "project-1234567890",
        data: {
          id: "project-1234567890",
          name: "Production observe",
          trace_type: "observe",
          model_type: "GenerativeLLM",
          workspace: "workspace-123",
          created_at: "2026-05-30T10:00:00Z",
          updated_at: "2026-05-30T11:00:00Z",
          url_path: "/dashboard/observe/project-1234567890/llm-tracing",
        },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("Shared project")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Production observe" }),
    ).toBeInTheDocument();
    expect(screen.getByText("observe")).toBeInTheDocument();
    expect(screen.getByText("GenerativeLLM")).toBeInTheDocument();
    expect(screen.getByText("Project details")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open project/i })).toHaveAttribute(
      "href",
      "/dashboard/observe/project-1234567890/llm-tracing",
    );
  });

  it("hides the Open project dashboard link for unauthenticated shared viewers", () => {
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "project",
        resource_id: "project-1234567890",
        data: {
          id: "project-1234567890",
          name: "Production observe",
          trace_type: "observe",
          model_type: "GenerativeLLM",
          workspace: "workspace-123",
          created_at: "2026-05-30T10:00:00Z",
          updated_at: "2026-05-30T11:00:00Z",
          url_path: "/dashboard/observe/project-1234567890/llm-tracing",
        },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("Shared project")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Production observe" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /Open project/i }),
    ).not.toBeInTheDocument();
  });

  it("keeps unsupported shared resource types bounded instead of crashing", () => {
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "eval_run",
        resource_id: "eval-run-123",
        data: { id: "eval-run-123", name: "Unsupported eval" },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("Shared eval_run")).toBeInTheDocument();
    expect(screen.getByText("Viewing shared eval_run")).toBeInTheDocument();
    expect(screen.getByText(/Unsupported eval/)).toBeInTheDocument();
  });
});

describe("SharedView simulation call rendering", () => {
  beforeEach(() => {
    mocks.useResolveSharedLink.mockReset();
  });

  const resolved = (data) => ({
    data: {
      resource_type: "call_execution",
      resource_id: "call-execution-1234567890",
      access_type: "public",
      data,
    },
    isLoading: false,
    isError: false,
    error: null,
  });

  it("renders a shared simulation voice call with recording and transcript", () => {
    mocks.useResolveSharedLink.mockReturnValue(
      resolved({
        id: "call-execution-1234567890",
        simulation_call_type: "voice",
        scenario: "Refund request",
        persona: "Maya",
        status: "completed",
        duration: 42,
        recordings: { stereo: "https://audio.example/stereo.wav" },
        transcript: [
          {
            speaker_role: "agent",
            content: "Hello, how can I help?",
            start_time: 0,
            end_time: 2,
          },
          {
            speaker_role: "customer",
            content: "I want a refund.",
            start_time: 2,
            end_time: 4,
          },
        ],
        function_calls: [],
      }),
    );

    render(<SharedView />);

    expect(screen.getByText("Shared voice call")).toBeInTheDocument();
    expect(screen.getByText("Refund request")).toBeInTheDocument();
    expect(screen.getByTestId("call-details-bar")).toHaveAttribute(
      "data-module",
      "simulate",
    );
    expect(screen.getByTestId("voice-audio")).toHaveTextContent(
      "https://audio.example/stereo.wav",
    );
    expect(screen.getByTestId("voice-transcript")).toHaveTextContent(
      "Hello, how can I help?|I want a refund.",
    );
    expect(screen.getByTestId("voice-transcript")).toHaveAttribute(
      "data-customer",
      "Maya",
    );
    expect(screen.queryByText(/Viewing shared/)).not.toBeInTheDocument();
  });

  it("hands a shared voice call's participants to its transcript, so others on the call show", () => {
    mocks.useResolveSharedLink.mockReturnValue(
      resolved({
        id: "call-execution-1234567890",
        simulation_call_type: "voice",
        scenario: "Refund request",
        persona: "Maya",
        status: "completed",
        has_customer: false,
        participants: [
          { id: "manager", name: "Mia", role: "manager", channel: "audio_mix" },
        ],
        transcript: [
          {
            speaker_role: "agent",
            content: "Hello.",
            start_time: 0,
            end_time: 1,
          },
        ],
        function_calls: [],
      }),
    );

    render(<SharedView />);

    const transcript = screen.getByTestId("voice-transcript");
    expect(transcript).toHaveAttribute("data-participants", "Mia");
    expect(transcript).toHaveAttribute("data-has-customer", "false");
  });

  it("renders a shared simulation chat as a read-only transcript", () => {
    mocks.useResolveSharedLink.mockReturnValue(
      resolved({
        id: "call-execution-1234567890",
        simulation_call_type: "text",
        scenario: "Cancel subscription",
        status: "completed",
        turn_count: 2,
        transcript: [
          {
            role: "user",
            speaker_role: "user",
            content: "Please cancel my plan.",
          },
          {
            role: "assistant",
            speaker_role: "assistant",
            content: "Your plan is cancelled.",
          },
        ],
        function_calls: [],
      }),
    );

    render(<SharedView />);

    expect(screen.getByText("Shared chat")).toBeInTheDocument();
    expect(screen.getByText("Cancel subscription")).toBeInTheDocument();
    expect(screen.getByText("Please cancel my plan.")).toBeInTheDocument();
    expect(screen.getByText("Your plan is cancelled.")).toBeInTheDocument();
    expect(screen.queryByTestId("voice-transcript")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /annotate|rerun|edit/i }),
    ).not.toBeInTheDocument();
  });
});

describe("SharedView Error Feed issue", () => {
  beforeEach(() => {
    mocks.useResolveSharedLink.mockReset();
  });

  it("renders a shared issue as the read-only issue page", () => {
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "error_feed_issue",
        resource_id: "E-LOCAL01",
        data: {
          issue: {
            row: {
              cluster_id: "E-LOCAL01",
              error: { name: "Agent promises refunds", type: "Policy" },
            },
          },
          overview: null,
          traces: null,
          trends: null,
          sidebar: null,
        },
      },
      isLoading: false,
      isError: false,
    });

    render(<SharedView />);

    const page = screen.getByTestId("issue-page");
    expect(page).toHaveTextContent("Agent promises refunds");
    expect(page).toHaveAttribute("data-token", "share-token");
    expect(screen.getByText("Shared issue")).toBeInTheDocument();
    expect(screen.getByText("E-LOCAL01")).toBeInTheDocument();
    expect(screen.queryByText("E-LOCAL01...")).not.toBeInTheDocument();
    expect(screen.getByText("View only")).toBeInTheDocument();
  });
});

describe("SharedView trace rendering", () => {
  beforeEach(() => {
    mocks.useResolveSharedLink.mockReset();
    mocks.spanPaneProps.mockReset();
  });

  it("opens a selected span read-only on the View only page", async () => {
    const user = userEvent.setup();
    mocks.useResolveSharedLink.mockReturnValue({
      data: {
        resource_type: "trace",
        resource_id: "trace-1234567890",
        data: {
          observation_spans: [
            {
              observation_span: {
                id: "span-1",
                trace: "trace-1234567890",
                project: "project-1",
                name: "llm call",
                observation_type: "llm",
                tags: [{ name: "billing", color: "#2563EB" }],
              },
              children: [],
            },
          ],
        },
      },
      isLoading: false,
      isError: false,
      error: null,
    });

    render(<SharedView />);

    expect(screen.getByText("View only")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "trace tree" }));

    expect(screen.getByText("span detail")).toBeInTheDocument();
    const paneProps = mocks.spanPaneProps.mock.lastCall[0];
    expect(paneProps.entry.observation_span.id).toBe("span-1");
    expect(paneProps.readOnly).toBe(true);
    // Signed out (no session): the pane asks for no annotations.
    expect(paneProps.annotationsUnavailable).toBe(true);
  });

  const resolvedTrace = ({ accessType = "public", entry = {} } = {}) => ({
    data: {
      resource_type: "trace",
      resource_id: "trace-1234567890",
      access_type: accessType,
      data: {
        observation_spans: [
          {
            observation_span: {
              id: "span-1",
              trace: "trace-1234567890",
              name: "ChatOpenAI",
            },
            children: [],
            ...entry,
          },
        ],
      },
    },
    isLoading: false,
    isError: false,
    error: null,
  });

  it("hands the pane the span's annotations a restricted link read", async () => {
    const user = userEvent.setup();
    // An invited teammate, signed in.
    mocks.auth = { authenticated: true, loading: false };
    const score = {
      id: "score-1",
      source_type: "observation_span",
      source_id: "span-1",
      label_id: "label-1",
      label_name: "walk label",
      label_type: "text",
      value: { text: "walk note" },
      score_source: "human",
      notes: "checked the refund policy",
      annotator_name: "Owner",
      updated_at: "2026-11-10T10:00:00Z",
    };
    const note = {
      id: "note-1",
      notes: "checked",
      annotator: "Owner",
      created_at: "2026-11-10T10:00:00Z",
    };
    mocks.useResolveSharedLink.mockReturnValue(
      resolvedTrace({
        accessType: "restricted",
        entry: {
          shared_annotations: { scores: [score], span_notes: [note] },
        },
      }),
    );

    render(<SharedView />);
    await user.click(screen.getByRole("button", { name: "trace tree" }));

    const paneProps = mocks.spanPaneProps.mock.lastCall[0];
    expect(paneProps.readOnly).toBe(true);
    expect(paneProps.sharedAnnotations).toEqual({
      scores: [score],
      spanNotes: [note],
    });
    expect(paneProps.annotationsUnavailable).toBe(false);
    expect(paneProps.annotationsPending).toBe(false);
  });

  it("hands the pane no link annotations on a public link", async () => {
    const user = userEvent.setup();
    mocks.useResolveSharedLink.mockReturnValue(resolvedTrace());

    render(<SharedView />);
    await user.click(screen.getByRole("button", { name: "trace tree" }));

    // Nothing came through the link, so the pane keeps R23's signed-out
    // line rather than an empty list from the link.
    const paneProps = mocks.spanPaneProps.mock.lastCall[0];
    expect(paneProps.sharedAnnotations).toBeUndefined();
    expect(paneProps.annotationsUnavailable).toBe(true);
  });

  const resolvedTraceWithSummary = (summary) => {
    const resolved = resolvedTrace();
    resolved.data.data.summary = summary;
    return resolved;
  };

  it("shows the trace totals the summary sends", () => {
    mocks.useResolveSharedLink.mockReturnValue(
      resolvedTraceWithSummary({
        total_spans: 2,
        total_duration_ms: 1500,
        total_tokens: 1234,
        total_cost: 0.0015,
      }),
    );

    render(<SharedView />);

    const row = screen.getByText("2 spans").parentElement;
    expect(within(row).getByText("1.5s")).toBeInTheDocument();
    expect(within(row).getByText("1,234 tokens")).toBeInTheDocument();
    expect(within(row).getByText("$0.0015")).toBeInTheDocument();
    expect(within(row).queryByText("-")).not.toBeInTheDocument();
  });

  it("shows zero totals as zero, not as missing", () => {
    mocks.useResolveSharedLink.mockReturnValue(
      resolvedTraceWithSummary({
        total_spans: 1,
        total_duration_ms: 0,
        total_tokens: 0,
        total_cost: 0,
      }),
    );

    render(<SharedView />);

    const row = screen.getByText("1 spans").parentElement;
    expect(within(row).getByText("0ms")).toBeInTheDocument();
    expect(within(row).getByText("0 tokens")).toBeInTheDocument();
    expect(within(row).getByText("$0.00")).toBeInTheDocument();
    expect(within(row).queryByText("-")).not.toBeInTheDocument();
  });

  it("holds the annotations while sign-in is still being checked", async () => {
    const user = userEvent.setup();
    mocks.auth = { authenticated: false, loading: true };
    mocks.useResolveSharedLink.mockReturnValue(resolvedTrace());

    render(<SharedView />);
    await user.click(screen.getByRole("button", { name: "trace tree" }));

    const paneProps = mocks.spanPaneProps.mock.lastCall[0];
    expect(paneProps.annotationsPending).toBe(true);
    expect(paneProps.sharedAnnotations).toBeUndefined();
  });
});

describe("SharedView error states", () => {
  beforeEach(() => {
    mocks.useResolveSharedLink.mockReset();
  });

  it.each([
    [401, "Sign in required"],
    [403, "Access denied"],
    [404, "Link not found"],
    [410, "Link expired"],
    [413, "Trace too large"],
    [503, "Something went wrong"],
  ])(
    "shows the %s screen from the interceptor's status",
    (statusCode, title) => {
      mocks.useResolveSharedLink.mockReturnValue({
        data: undefined,
        isLoading: false,
        isError: true,
        error: { statusCode, message: "<b>server text</b>", error: "raw" },
      });

      render(<SharedView />);

      expect(screen.getByText(title)).toBeInTheDocument();
      expect(screen.queryByText(/server text|raw/)).not.toBeInTheDocument();
    },
  );
});
