import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import ContentPanel from "../annotate/content-panel";

const { mockUseGetTraceDetail } = vi.hoisted(() => ({
  mockUseGetTraceDetail: vi.fn(() => ({ data: null, isLoading: false })),
}));

const imagineMocks = vi.hoisted(() => ({
  savedViews: [],
  toolbarProps: vi.fn(),
  imagineProps: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() =>
      Promise.resolve({
        data: {
          status: "completed",
          simulation_call_type: "voice",
          scenario: "Greet the customer",
          scenario_columns: {
            persona: { column_name: "persona", value: "Impatient customer" },
          },
          transcripts: [],
          eval_outputs: {},
        },
      }),
    ),
  },
  endpoints: {
    project: {
      traceSession: "/tracer/trace-session/",
    },
    testExecutions: {
      callDetail: (id) => `/simulate/call-executions/${id}/`,
    },
  },
}));

vi.mock("src/components/VoiceDetailDrawerV2/ScenarioView", () => ({
  default: ({ data }) => (
    <div data-testid="new-scenario-view">{data.scenario}</div>
  ),
}));

vi.mock("src/components/VoiceDetailDrawerV2", () => ({
  default: ({ data, embedded, hiddenActionIds = [], hideAnnotationTab }) => (
    <div
      data-testid="voice-drawer"
      data-scenario={data?.scenario}
      data-embedded={String(embedded)}
      data-hidden-actions={hiddenActionIds.join(",")}
      data-hide-annotation={String(hideAnnotationTab)}
    />
  ),
}));

vi.mock("src/components/ChatDetailDrawerV2", () => ({
  default: ({ data, embedded, hideAnnotationTab }) => (
    <div
      data-testid="chat-drawer"
      data-scenario={data?.scenario}
      data-embedded={String(embedded)}
      data-hide-annotation={String(hideAnnotationTab)}
    />
  ),
}));

vi.mock("src/sections/projects/TracesDrawer/SessionHistory", () => ({
  default: ({ traceDetail = [], onTraceClick }) => (
    <div data-testid="session-history">
      {traceDetail.map((trace) => (
        <button
          type="button"
          key={trace.trace_id}
          data-testid={`session-trace-${trace.trace_id}`}
          onClick={() => onTraceClick?.(trace.trace_id)}
        >
          {trace.input}
        </button>
      ))}
    </div>
  ),
}));

vi.mock("src/sections/test-detail/TestDetailDrawer/AudioPlayerCustom", () => ({
  default: () => <div data-testid="audio-player" />,
}));

vi.mock("src/components/CallLogsDetailDrawer/LeftSection", () => ({
  default: () => <div data-testid="left-section" />,
}));

vi.mock(
  "src/sections/test-detail/TestDetailDrawer/TestDetailDrawerRightSection",
  () => ({
    default: () => <div data-testid="right-section" />,
  }),
);

vi.mock("src/components/CallLogsDetailDrawer/RightSection", () => ({
  default: () => <div data-testid="call-right-section" />,
}));

vi.mock("src/components/traceDetail/SpanTreeTimeline", () => ({
  default: () => <div data-testid="span-tree" />,
}));

vi.mock("src/components/traceDetail/SpanDetailPane", () => ({
  // eslint-disable-next-line react/prop-types -- test stub
  default: ({ projectId }) => (
    <div data-testid="span-detail" data-project-id={projectId} />
  ),
}));

vi.mock("src/components/traceDetail/TraceLeftPanel", () => ({
  default: () => <div data-testid="trace-left-panel" />,
}));

vi.mock("src/components/traceDetail/DrawerToolbar", () => ({
  default: (props) => {
    imagineMocks.toolbarProps(props);
    // eslint-disable-next-line react/prop-types -- test stub
    return <div data-testid="drawer-toolbar">{props.rightSlot}</div>;
  },
  // eslint-disable-next-line react/prop-types -- test stub
  ToolbarPill: ({ icon, label, onClick }) => (
    <button
      type="button"
      data-testid="toolbar-pill"
      data-icon={icon}
      onClick={onClick}
    >
      {label}
    </button>
  ),
}));

vi.mock("src/components/traceDetail/TraceDisplayPanel", () => ({
  default: () => <div data-testid="trace-display-panel" />,
  DEFAULT_VIEW_CONFIG: {
    viewMode: "tree",
    spanTypeFilter: null,
    visibleMetrics: {
      latency: true,
      tokens: true,
      cost: false,
      evals: false,
      annotations: false,
      events: false,
    },
    showAgentGraph: true,
  },
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mockUseGetTraceDetail(...args),
}));

vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({
    data: { custom_views: imagineMocks.savedViews },
  }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("src/components/imagine/ImagineTab", () => ({
  default: (props) => {
    imagineMocks.imagineProps(props);
    return <div data-testid="imagine-tab" />;
  },
}));

vi.mock("src/components/imagine/useImagineStore", () => ({
  default: {
    getState: () => ({
      reset: vi.fn(),
    }),
  },
}));

vi.mock("src/components/custom-dialog/confirm-dialog", () => ({
  default: () => null,
}));

function renderWithQuery(ui) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

describe("Annotation queue ContentPanel", () => {
  const clipboardWriteText = vi.fn(() => Promise.resolve());

  beforeEach(() => {
    clipboardWriteText.mockClear();
    imagineMocks.savedViews = [];
    mockUseGetTraceDetail.mockReset();
    mockUseGetTraceDetail.mockReturnValue({ data: null, isLoading: false });
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: clipboardWriteText },
      configurable: true,
    });
    axios.get.mockResolvedValue({
      data: {
        status: "completed",
        simulation_call_type: "voice",
        scenario: "Greet the customer",
        scenario_columns: {
          persona: { column_name: "persona", value: "Impatient customer" },
        },
        transcript: [],
        eval_outputs: {},
      },
    });
  });

  it("uses the voice drawer for voice call execution queue items", async () => {
    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "call_execution",
          source_content: { call_id: "call-1" },
        }}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
        "data-scenario",
        "Greet the customer",
      );
    });
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-embedded",
      "true",
    );
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-hide-annotation",
      "true",
    );
    expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
      "data-hidden-actions",
      "queue,tags",
    );
    expect(screen.queryByTestId("new-scenario-view")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "View session" }),
    ).not.toBeInTheDocument();
  });

  it("renders ChatDetailDrawerV2 (embedded) for chat call execution queue items", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        status: "completed",
        simulation_call_type: "text",
        scenario: "Answer the customer",
        scenario_columns: {},
        transcript: [],
        eval_outputs: {},
      },
    });

    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "call_execution",
          source_content: { call_id: "chat-call-1" },
        }}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("chat-drawer")).toBeInTheDocument();
    });
    expect(screen.getByTestId("chat-drawer")).toHaveAttribute(
      "data-embedded",
      "true",
    );
    expect(screen.getByTestId("chat-drawer")).toHaveAttribute(
      "data-hide-annotation",
      "true",
    );
    // Chat sims no longer use the voice drawer or the legacy ScenarioView path.
    expect(screen.queryByTestId("voice-drawer")).not.toBeInTheDocument();
    expect(screen.queryByTestId("new-scenario-view")).not.toBeInTheDocument();
  });

  it("uses the voice drawer for conversation traces outside simulator projects", async () => {
    axios.get.mockResolvedValue({
      data: {
        result: {
          status: "ended",
          scenario_name: "Vapi inbound call",
          transcript: [],
          eval_outputs: {},
        },
      },
    });

    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "trace",
          source_content: {
            trace_id: "trace-voice-1",
            observation_type: "conversation",
            project_source: "prototype",
          },
        }}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("voice-drawer")).toHaveAttribute(
        "data-scenario",
        "Vapi inbound call",
      );
    });
    expect(screen.queryByTestId("trace-display-panel")).not.toBeInTheDocument();
  });

  it("falls back to the inline trace view when voice call detail is empty", async () => {
    axios.get.mockResolvedValue({ data: {} });

    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "trace",
          source_content: {
            trace_id: "trace-voice-2",
            observation_type: "conversation",
            project_source: "prototype",
          },
        }}
      />,
    );

    await screen.findByTestId("trace-display-panel");
    expect(screen.queryByTestId("voice-drawer")).not.toBeInTheDocument();
  });

  it("copies every dataset field including JSON objects and booleans", async () => {
    const user = userEvent.setup();

    render(
      <ContentPanel
        item={{
          source_type: "dataset_row",
          source_content: {
            fields: {
              approved: false,
              options: {
                expected: false,
                alternatives: ["passed", "failed"],
              },
            },
            field_types: {
              approved: "boolean",
              options: "json",
            },
          },
        }}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Copy approved" }));
    await waitFor(async () => {
      await expect(navigator.clipboard.readText()).resolves.toBe("False");
    });

    await user.click(screen.getByRole("button", { name: "Copy options" }));
    await waitFor(async () => {
      await expect(navigator.clipboard.readText()).resolves.toBe(
        JSON.stringify(
          {
            expected: false,
            alternatives: ["passed", "failed"],
          },
          null,
          2,
        ),
      );
    });
    expect(
      screen.queryByRole("button", { name: "View session" }),
    ).not.toBeInTheDocument();
  });

  it("renders session traces without the legacy trace detail drawer", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        result: {
          session_metadata: { total_traces: 1 },
          response: [
            {
              trace_id: "trace-123",
              input: "customer asks for help",
              output: "assistant responds",
              system_metrics: {},
              evals_metrics: {},
            },
          ],
          next: null,
        },
      },
    });

    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "trace_session",
          source_content: { session_id: "session-123" },
        }}
      />,
    );

    // Session traces render, and the legacy trace-detail-drawer is gone — the
    // per-card "View Trace" button now opens TraceDetailDrawerV2 instead.
    expect(
      await screen.findByText("customer asks for help"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("trace-detail-drawer")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "View session" }),
    ).not.toBeInTheDocument();
  });

  it("renders prototype run content without a View session action", () => {
    render(
      <ContentPanel
        item={{
          source_type: "prototype_run",
          source_content: {
            name: "My prototype",
            prompt: "hello",
            response: "world",
          },
        }}
      />,
    );

    expect(screen.getByText("Prototype")).toBeInTheDocument();
    expect(screen.getByText("My prototype")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "View session" }),
    ).not.toBeInTheDocument();
  });

  it("reads the span's annotations from the project the trace shows", () => {
    mockUseGetTraceDetail.mockReturnValue({
      data: {
        trace: { project: "proj-1", session: null, tags: [] },
        observation_spans: [
          { observation_span: { id: "span-1", trace: "trace-1" } },
        ],
      },
      isLoading: false,
    });

    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "observation_span",
          source_content: { trace_id: "trace-1", span_id: "span-1" },
        }}
      />,
    );

    expect(screen.getByTestId("span-detail")).toHaveAttribute(
      "data-project-id",
      "proj-1",
    );
  });

  it("opens the view an Imagine tab just saved", () => {
    mockUseGetTraceDetail.mockReturnValue({
      data: {
        trace: { project: "proj-1", session: null, tags: [] },
        observation_spans: [],
      },
      isLoading: false,
    });
    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "trace",
          source_content: { trace_id: "trace-1" },
        }}
      />,
    );
    act(() => imagineMocks.toolbarProps.mock.lastCall[0].onCreateImagineTab());
    expect(imagineMocks.imagineProps.mock.lastCall[0].savedViewId).toBeNull();

    // The save adds the view to the list before telling the tab
    imagineMocks.savedViews = [
      {
        id: "view-new",
        name: "Latency",
        tab_type: "imagine",
        config: { widgets: [], conversation_id: "conv-1" },
      },
    ];
    act(() => imagineMocks.imagineProps.mock.lastCall[0].onSaved("view-new"));

    expect(imagineMocks.toolbarProps.mock.lastCall[0].activeTabId).toBe(
      "view-new",
    );
    const imagine = imagineMocks.imagineProps.mock.lastCall[0];
    expect(imagine.savedViewId).toBe("view-new");
    expect(imagine.readOnly).toBe(true);
    expect(imagine.savedConversationId).toBe("conv-1");
  });

  it("shows the trace drawer's default for everyone as no tab", () => {
    mockUseGetTraceDetail.mockReturnValue({
      data: {
        trace: { project: "proj-1", session: null, tags: [] },
        observation_spans: [],
      },
      isLoading: false,
    });
    imagineMocks.savedViews = [
      { id: "slow", name: "Slow traces", tab_type: "traces", config: {} },
      {
        id: "drawer-default",
        name: "Default trace drawer view",
        tab_type: "trace_drawer",
        visibility: "project",
        config: { display: { viewMode: "timeline" } },
      },
      { id: "latency", name: "Latency", tab_type: "imagine", config: {} },
    ];
    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "trace",
          source_content: { trace_id: "trace-1" },
        }}
      />,
    );

    expect(
      imagineMocks.toolbarProps.mock.lastCall[0].tabs.map((tab) => tab.id),
    ).toEqual(["trace", "slow", "latency"]);
  });

  // The same trace id can live in several projects; the queue item's content
  // was read from one project's copy, so the detail read must pin to it.
  it.each(["trace", "observation_span"])(
    "pins the inline %s read to the queue item's project",
    (sourceType) => {
      renderWithQuery(
        <ContentPanel
          item={{
            source_type: sourceType,
            source_content: {
              trace_id: "trace-1",
              span_id: "span-1",
              project_id: "proj-item",
              observation_type: "llm",
            },
          }}
        />,
      );

      expect(mockUseGetTraceDetail).toHaveBeenCalled();
      for (const [traceId, { projectId }] of mockUseGetTraceDetail.mock.calls) {
        expect([traceId, projectId]).toEqual(["trace-1", "proj-item"]);
      }
    },
  );

  it("pins the voice call read and its inline fallback to the queue item's project", async () => {
    axios.get.mockResolvedValue({ data: {} });

    renderWithQuery(
      <ContentPanel
        item={{
          source_type: "trace",
          source_content: {
            trace_id: "trace-voice-3",
            observation_type: "conversation",
            project_source: "simulator",
            project_id: "proj-item",
          },
        }}
      />,
    );

    await screen.findByTestId("trace-display-panel");
    const voiceReads = axios.get.mock.calls.filter(
      ([, config]) => config?.params?.trace_id === "trace-voice-3",
    );
    expect(voiceReads).toHaveLength(1);
    expect(voiceReads[0][1].params).toEqual({
      trace_id: "trace-voice-3",
      project_id: "proj-item",
    });
    expect(mockUseGetTraceDetail).toHaveBeenCalledWith("trace-voice-3", {
      projectId: "proj-item",
    });
  });

  // Items with no trace_id fall back to the plain Input/Output view. For an
  // items_v1 row whose side could not be rebuilt, that text is a preview.
  describe("fallback content marked content_unavailable", () => {
    it.each([
      ["trace", ["input"]],
      ["observation_span", ["output"]],
    ])("unit: marks a %s item's preview side", (sourceType, sides) => {
      render(
        <ContentPanel
          item={{
            source_type: sourceType,
            source_content: {
              name: "refund-agent",
              input: "What is the refund pol",
              output: "Refunds are issued within",
              content_unavailable: sides,
            },
          }}
        />,
      );

      expect(screen.getByText("What is the refund pol")).toBeInTheDocument();
      expect(
        screen.getByTestId("content-unavailable-chip"),
      ).toBeInTheDocument();
      expect(
        screen.getByText("Full content unavailable — preview shown"),
      ).toBeInTheDocument();
    });

    it.each(["trace", "observation_span"])(
      "unit: shows no marker for an inline %s item",
      (sourceType) => {
        render(
          <ContentPanel
            item={{
              source_type: sourceType,
              source_content: {
                name: "refund-agent",
                input: "What is the refund policy?",
                output: "Refunds are issued within 5 days.",
              },
            }}
          />,
        );

        expect(
          screen.getByText("What is the refund policy?"),
        ).toBeInTheDocument();
        expect(
          screen.getByText("Refunds are issued within 5 days."),
        ).toBeInTheDocument();
        expect(
          screen.queryByTestId("content-unavailable-chip"),
        ).not.toBeInTheDocument();
      },
    );
  });

  describe("View session for trace / span items", () => {
    it("shows View session when the loaded trace has a parent session", () => {
      mockUseGetTraceDetail.mockReturnValue({
        data: {
          trace: {
            project: "proj-1",
            session: "session-abc",
            tags: [],
          },
          observation_spans: [],
        },
        isLoading: false,
      });

      renderWithQuery(
        <ContentPanel
          item={{
            source_type: "trace",
            source_content: { trace_id: "trace-1" },
          }}
        />,
      );

      expect(
        screen.getByRole("button", { name: "View session" }),
      ).toBeInTheDocument();
      expect(screen.getByTestId("drawer-toolbar")).toBeInTheDocument();
    });

    it("hides View session when the loaded trace has no parent session", () => {
      mockUseGetTraceDetail.mockReturnValue({
        data: {
          trace: {
            project: "proj-1",
            session: null,
            tags: [],
          },
          observation_spans: [],
        },
        isLoading: false,
      });

      renderWithQuery(
        <ContentPanel
          item={{
            source_type: "observation_span",
            source_content: { trace_id: "trace-1", span_id: "span-1" },
          }}
        />,
      );

      expect(screen.getByTestId("drawer-toolbar")).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "View session" }),
      ).not.toBeInTheDocument();
    });

    it("opens session detail when View session is clicked", async () => {
      const user = userEvent.setup();
      mockUseGetTraceDetail.mockReturnValue({
        data: {
          trace: {
            project: "proj-1",
            session: "session-abc",
            tags: [],
          },
          observation_spans: [],
        },
        isLoading: false,
      });
      axios.get.mockResolvedValueOnce({
        data: {
          result: {
            session_metadata: { total_traces: 1 },
            response: [
              {
                trace_id: "trace-in-session",
                input: "session conversation turn",
                output: "assistant reply",
                system_metrics: {},
                evals_metrics: {},
              },
            ],
            next: null,
          },
        },
      });

      renderWithQuery(
        <ContentPanel
          item={{
            source_type: "trace",
            source_content: { trace_id: "trace-1" },
          }}
        />,
      );

      await user.click(screen.getByRole("button", { name: "View session" }));

      expect(
        await screen.findByRole("button", { name: "Back to trace" }),
      ).toBeInTheDocument();
      expect(
        await screen.findByText("session conversation turn"),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "View session" }),
      ).not.toBeInTheDocument();
    });
  });

  // The item as annotate-detail serves it: `review_content` is what
  // futureagi/model_hub/tests/test_experiment_review_items.py reads back.
  describe("items that review an experiment's answer", () => {
    const review = (review_content, source_content) => ({
      id: "item-1",
      source_type: "dataset_row",
      status: "pending",
      source_content: source_content ?? {
        type: "dataset_row",
        dataset_name: "Golden set",
        row_order: 0,
        fields: {},
      },
      review_content,
    });
    const rubric = {
      input: { question: "2 + 2" },
      expected: { answer: "the number 4" },
      output: "four",
      mode: "rubric",
      candidates: [{ slot: 1, status: "completed", output: "four" }],
    };

    it("shows the answer to judge with its input and the expected answer", () => {
      renderWithQuery(<ContentPanel item={review(rubric)} />);
      expect(screen.getByText("Answer")).toBeVisible();
      expect(screen.getByText("four")).toBeVisible();
      expect(screen.getByText("question")).toBeVisible();
      expect(screen.getByText("2 + 2")).toBeVisible();
      expect(screen.getByText("the number 4")).toBeVisible();
      expect(screen.getByText("Dataset: Golden set · Row #0")).toBeVisible();
    });

    it("names two answers by the letters of the label, in the order sent", () => {
      renderWithQuery(
        <ContentPanel
          item={review({
            input: { question: "2 + 2" },
            expected: null,
            mode: "pairwise",
            candidates: [
              { slot: 1, side: "B", status: "completed", output: "five" },
              { slot: 2, side: "A", status: "completed", output: "four" },
            ],
          })}
        />,
      );
      const heads = screen.getAllByText(/^Response [AB]$/);
      expect(heads.map((head) => head.textContent)).toEqual([
        "Response B",
        "Response A",
      ]);
      expect(heads[0].parentElement).toHaveTextContent("five");
      expect(heads[1].parentElement).toHaveTextContent("four");
      // Nothing is expected here, so no empty block says so.
      expect(screen.queryByText("Expected")).not.toBeInTheDocument();
    });

    it("shows one plain value whole", () => {
      renderWithQuery(
        <ContentPanel
          item={review({ ...rubric, input: "plain question", expected: "4" })}
        />,
      );
      expect(screen.getByText("plain question")).toBeVisible();
    });

    it("still shows the answer when the dataset row was deleted", () => {
      renderWithQuery(
        <ContentPanel
          item={review(rubric, { type: "dataset_row", deleted: true })}
        />,
      );
      expect(screen.getByText("four")).toBeVisible();
    });

    it("leaves other dataset rows as they were", () => {
      renderWithQuery(
        <ContentPanel
          item={review(null, {
            type: "dataset_row",
            dataset_name: "Golden set",
            row_order: 0,
            fields: { question: "2 + 2" },
          })}
        />,
      );
      expect(screen.getByText("Dataset Row")).toBeVisible();
      expect(screen.getByText("2 + 2")).toBeVisible();
      expect(screen.queryByText("Answer")).not.toBeInTheDocument();
    });
  });

  describe("pairwise items", () => {
    const row = (id, answer) => ({
      type: "dataset_row",
      source_type: "dataset_row",
      source_id: id,
      dataset_name: "Answers",
      row_order: 1,
      fields: { answer },
      field_types: { answer: "text" },
    });
    const pair = (source_a, source_b) => ({
      source_type: "pairwise",
      source_content: { type: "pairwise", source_a, source_b },
    });
    const side = (letter) =>
      within(screen.getByRole("region", { name: `Source ${letter}` }));

    it("shows both sources side by side, or one alone", async () => {
      const user = userEvent.setup();
      renderWithQuery(
        <ContentPanel
          item={pair(row("row-a", "short"), row("row-b", "long"))}
        />,
      );

      expect(side("A").getByText("short")).toBeInTheDocument();
      expect(side("B").getByText("long")).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Only B" }));
      expect(side("B").getByText("long")).toBeInTheDocument();
      expect(screen.queryByRole("region", { name: "Source A" })).toBeNull();
    });

    it("compares two traces by their content and opens the whole trace alone", async () => {
      const user = userEvent.setup();
      const trace = (id, output) => ({
        type: "trace",
        source_type: "trace",
        source_id: id,
        trace_id: id,
        project_id: "project-1",
        input: "Same question",
        output,
      });
      renderWithQuery(
        <ContentPanel
          item={pair(trace("trace-a", "yes"), trace("trace-b", "no"))}
        />,
      );

      expect(side("A").getByText("yes")).toBeInTheDocument();
      expect(side("B").getByText("no")).toBeInTheDocument();
      expect(mockUseGetTraceDetail).not.toHaveBeenCalled();

      await user.click(screen.getByRole("button", { name: "Only A" }));
      expect(mockUseGetTraceDetail).toHaveBeenCalledWith("trace-a", {
        projectId: "project-1",
      });
    });

    it("still shows B when A was deleted", () => {
      renderWithQuery(
        <ContentPanel
          item={pair(
            { type: "dataset_row", source_type: "dataset_row", deleted: true },
            row("row-b", "long"),
          )}
        />,
      );

      expect(
        side("A").getByText("Source item has been deleted."),
      ).toBeInTheDocument();
      expect(side("B").getByText("long")).toBeInTheDocument();
    });
  });
});
