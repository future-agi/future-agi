import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import axios from "src/utils/axios";
import ImagineTab from "../ImagineTab";
import useImagineStore from "../useImagineStore";
import { runAnalysis } from "../useDynamicAnalysis";

const ANALYSIS_URL = "/tracer/imagine-analysis/";

const mocks = vi.hoisted(() => ({
  createSavedView: vi.fn(),
  // The Falcon chat the Imagine chat panel shows.
  falcon: {
    messages: [],
    currentConversationId: null,
    setCurrentConversation: vi.fn(),
  },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    imagineAnalysis: {
      trigger: "/tracer/imagine-analysis/",
      poll: "/tracer/imagine-analysis/",
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("src/api/project/saved-views", () => ({
  useCreateSavedView: () => ({
    mutate: mocks.createSavedView,
    isPending: false,
  }),
}));

vi.mock("src/sections/falcon-ai/store/useFalconStore", () => ({
  default: { getState: () => mocks.falcon },
}));

vi.mock("../ImagineChatPanel", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ImagineChatPanelStub() {
      return null;
    }),
  };
});

// Only the markdown widget is used here; skip the chart and grid widgets.
vi.mock("../widgets", async () => {
  const { default: markdown } = await import("../widgets/WidgetMarkdown");
  return { default: { markdown } };
});

const VIEW_ID = "7b0c6a52-3f6e-4f0a-9a43-1d2f3c4b5a69";
const OTHER_VIEW_ID = "c1d2e3f4-a5b6-4c7d-8e9f-0a1b2c3d4e5f";
const PROJECT_A = "2f1d6c3e-8a4b-4c5d-9e6f-7a8b9c0d1e2f";
const PROJECT_B = "5c4b3a29-1807-4f6e-8d5c-4b3a29180706";
const TRACE_1 = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
const TRACE_2 = "9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f";
const QUEUE_ID = "3e2d1c0b-a998-4877-a665-544332211009";
const SUMMARY = "Initial summary of this trace";
const SAVE_PROMPT = "Save this view to run this analysis on the trace.";
const ANALYZING = "Analyzing this trace...";
const traceData = { spans: [], summary: {} };
const summaryWidget = {
  id: "summary",
  type: "markdown",
  title: "Trace summary",
  dynamicAnalysis: { prompt: "Summarize this trace" },
  config: { content: SUMMARY },
};
const notesWidget = {
  id: "notes",
  type: "markdown",
  title: "Notes",
  config: { content: "Saved notes" },
};

// The request a reply answers: sent from the draft view on this trace.
const fromDraft = (projectId, traceId) => ({
  projectId,
  traceId,
  viewId: null,
});

// Falcon renders `widget` in its reply to the request sent from `origin`.
const reply = (widget, origin) =>
  act(() => {
    const { applyWidgetRender } = useImagineStore.getState();
    applyWidgetRender({ action: "add", widget }, origin);
  });

const draftTab = ({ projectId = PROJECT_A, traceId = TRACE_1 } = {}) => (
  <ImagineTab traceId={traceId} projectId={projectId} traceData={traceData} />
);

const savedTab = ({
  viewId = VIEW_ID,
  projectId = PROJECT_A,
  traceId = TRACE_1,
  widgets = [summaryWidget],
  conversationId,
} = {}) => (
  <ImagineTab
    traceId={traceId}
    projectId={projectId}
    traceData={traceData}
    readOnly
    savedViewId={viewId}
    savedWidgets={widgets}
    savedConversationId={conversationId}
  />
);

const completed = (content) => ({
  data: {
    result: {
      analyses: [{ widget_id: "summary", status: "completed", content }],
    },
  },
});

describe("ImagineTab dynamic analysis", () => {
  beforeEach(() => {
    useImagineStore.getState().reset();
    mocks.falcon.currentConversationId = null;
    axios.post.mockResolvedValue({ data: { result: { analyses: [] } } });
    axios.get.mockResolvedValue({ data: { result: { analyses: [] } } });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
    mocks.createSavedView.mockReset();
    useImagineStore.getState().reset();
    window.history.pushState({}, "", "/");
  });

  it("shows the summary Falcon returned for this trace in an unsaved view without running analysis", () => {
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));

    render(draftTab());

    expect(screen.getByText(SUMMARY)).toBeInTheDocument();
    expect(screen.queryByText(ANALYZING)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /rerun/i }),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("asks to save an unsaved view that has no initial summary", () => {
    reply({ ...summaryWidget, config: {} }, fromDraft(PROJECT_A, TRACE_1));

    render(draftTab());

    expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();
    expect(screen.queryByText(ANALYZING)).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("drops a reply whose request is unknown", () => {
    reply(summaryWidget, null);

    render(draftTab());

    expect(screen.queryByText("Trace summary")).not.toBeInTheDocument();
    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();
  });

  it("does not show an unsaved view's summary on another trace", () => {
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));

    const { rerender } = render(draftTab({ traceId: TRACE_1 }));
    expect(screen.getByText(SUMMARY)).toBeInTheDocument();

    rerender(draftTab({ traceId: TRACE_2 }));

    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();
    expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /rerun/i }),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();

    // The summary still belongs to the first trace.
    rerender(draftTab({ traceId: TRACE_1 }));
    expect(screen.getByText(SUMMARY)).toBeInTheDocument();
  });

  it("does not show one project's summary on the same trace id in another project", () => {
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));

    // The drawer steps to a row of another project that reuses the trace id.
    const { rerender } = render(draftTab({ projectId: PROJECT_B }));

    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();
    expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();

    rerender(draftTab({ projectId: PROJECT_A }));
    expect(screen.getByText(SUMMARY)).toBeInTheDocument();
  });

  it("shows a late summary on the trace that requested it, not the trace on screen", () => {
    const { rerender } = render(draftTab({ traceId: TRACE_1 }));
    // The user moves to the next trace before Falcon answers for the first.
    rerender(draftTab({ traceId: TRACE_2 }));

    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));

    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();
    expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();

    rerender(draftTab({ traceId: TRACE_1 }));
    expect(screen.getByText(SUMMARY)).toBeInTheDocument();
  });

  it("shows a reply for the next trace even when its text matches the first", () => {
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));
    const { rerender } = render(draftTab({ traceId: TRACE_1 }));
    rerender(draftTab({ traceId: TRACE_2 }));
    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();

    // Falcon answers a request sent on the second trace with the same text.
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_2));

    expect(screen.getByText(SUMMARY)).toBeInTheDocument();
  });

  it("keeps the summary on its trace after the tab is remounted", () => {
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));

    const { unmount } = render(draftTab({ traceId: TRACE_1 }));
    unmount();

    render(draftTab({ traceId: TRACE_2 }));

    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();
    expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();
  });

  it("saves the analysis prompt without the summary Falcon wrote for a trace", () => {
    reply(summaryWidget, fromDraft(PROJECT_A, TRACE_1));
    // The drawer has stepped to another project's row with the same trace id.
    render(draftTab({ projectId: PROJECT_B }));

    fireEvent.click(screen.getByRole("button", { name: "Save View" }));
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));

    expect(mocks.createSavedView).toHaveBeenCalledTimes(1);
    const [payload] = mocks.createSavedView.mock.calls[0];
    expect(payload.project_id).toBe(PROJECT_B);
    expect(payload.config.widgets).toEqual([
      {
        id: "summary",
        type: "markdown",
        title: "Trace summary",
        dynamicAnalysis: { prompt: "Summarize this trace" },
        config: {},
      },
    ]);
    expect(JSON.stringify(payload)).not.toContain(SUMMARY);
  });

  it("opens the view it saves and runs the analysis there", () => {
    let created = null;
    mocks.createSavedView.mockImplementation((payload, { onSuccess }) => {
      created = { id: VIEW_ID, ...payload };
      onSuccess({ data: { result: created } });
    });
    // Stands in for a drawer: it opens the view `onSaved` names.
    function Drawer() {
      const [view, setView] = useState(null);
      return (
        <ImagineTab
          traceId={TRACE_1}
          projectId={PROJECT_A}
          traceData={traceData}
          savedViewId={view?.id}
          savedWidgets={view?.config.widgets}
          onSaved={(id) => setView(id === created?.id ? created : null)}
        />
      );
    }
    reply({ ...summaryWidget, config: {} }, fromDraft(PROJECT_A, TRACE_1));
    render(<Drawer />);
    expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save View" }));
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));

    expect(screen.queryByText(SAVE_PROMPT)).not.toBeInTheDocument();
    expect(screen.getByText(ANALYZING)).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(ANALYSIS_URL, {
      saved_view_id: VIEW_ID,
      trace_id: TRACE_1,
      project_id: PROJECT_A,
      widgets: [{ widget_id: "summary", prompt: "Summarize this trace" }],
    });
  });

  it("does not rerun analysis without a saved view", () => {
    const options = { savedViewId: null, projectId: PROJECT_A };
    expect(runAnalysis(summaryWidget, TRACE_1)).toBe(false);
    expect(runAnalysis(summaryWidget, TRACE_1, options)).toBe(false);
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("starts no analysis for a draft's trace while another drawer has a saved view open", async () => {
    vi.useFakeTimers();
    reply(
      { ...summaryWidget, id: "draft-summary", config: {} },
      fromDraft(PROJECT_A, TRACE_1),
    );

    render(
      <>
        <div data-testid="draft-drawer">{draftTab({ traceId: TRACE_1 })}</div>
        <div data-testid="saved-drawer">{savedTab({ traceId: TRACE_2 })}</div>
      </>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });

    const requestedTraces = [
      ...axios.post.mock.calls.map(([, body]) => body.trace_id),
      ...axios.get.mock.calls.map(([, config]) => config.params.trace_id),
    ];
    expect(requestedTraces).toContain(TRACE_2);
    expect(requestedTraces).not.toContain(TRACE_1);
    // Each drawer still shows its own view's widgets.
    const draft = within(screen.getByTestId("draft-drawer"));
    expect(draft.getByText(SAVE_PROMPT)).toBeInTheDocument();
    const saved = within(screen.getByTestId("saved-drawer"));
    expect(saved.getByText(ANALYZING)).toBeInTheDocument();
  });

  it("runs analysis for a saved view outside Observe under the view's project", async () => {
    // An annotation queue: its URL has no observe segment to read a project
    // from, so the request must carry the one the caller passed.
    window.history.pushState(
      {},
      "",
      `/dashboard/annotations/queues/${QUEUE_ID}/annotate`,
    );
    vi.useFakeTimers();
    let triggered = false;
    axios.post.mockImplementation(async (url, body) => {
      triggered ||=
        body.saved_view_id === VIEW_ID &&
        body.trace_id === TRACE_2 &&
        body.project_id === PROJECT_A;
      return { data: { result: { analyses: [] } } };
    });
    // The result exists only once a request the endpoint accepts was sent.
    axios.get.mockImplementation(async () =>
      triggered
        ? completed("Fresh summary for trace two")
        : { data: { result: { analyses: [] } } },
    );

    render(savedTab({ traceId: TRACE_2 }));

    expect(screen.getByText(ANALYZING)).toBeInTheDocument();
    expect(screen.queryByText(SUMMARY)).not.toBeInTheDocument();
    // One request for the analysis the view lacks, with its whole identity.
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(ANALYSIS_URL, {
      saved_view_id: VIEW_ID,
      trace_id: TRACE_2,
      project_id: PROJECT_A,
      widgets: [{ widget_id: "summary", prompt: "Summarize this trace" }],
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });

    expect(axios.get).toHaveBeenCalledWith(ANALYSIS_URL, {
      params: { saved_view_id: VIEW_ID, trace_id: TRACE_2 },
    });
    expect(screen.getByText("Fresh summary for trace two")).toBeInTheDocument();
    expect(screen.queryByText(ANALYZING)).not.toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it("shows each saved view its own analysis of a widget id they share", async () => {
    const answers = {
      [VIEW_ID]: "First view's answer",
      [OTHER_VIEW_ID]: "Second view's answer",
    };
    axios.post.mockImplementation(async (url, body) =>
      completed(answers[body.saved_view_id]),
    );

    const { rerender } = render(savedTab());
    expect(await screen.findByText("First view's answer")).toBeInTheDocument();

    // The same drawer opens another view on the same trace whose widget has
    // the same id but its own prompt.
    const otherSummary = {
      ...summaryWidget,
      dynamicAnalysis: { prompt: "List the errors" },
    };
    rerender(savedTab({ viewId: OTHER_VIEW_ID, widgets: [otherSummary] }));

    expect(await screen.findByText("Second view's answer")).toBeInTheDocument();
    expect(screen.queryByText("First view's answer")).not.toBeInTheDocument();
    expect(axios.post).toHaveBeenLastCalledWith(ANALYSIS_URL, {
      saved_view_id: OTHER_VIEW_ID,
      trace_id: TRACE_1,
      project_id: PROJECT_A,
      widgets: [{ widget_id: "summary", prompt: "List the errors" }],
    });

    rerender(savedTab());
    expect(screen.getByText("First view's answer")).toBeInTheDocument();
  });

  it("opens a saved view with no widgets or conversation empty", () => {
    const { rerender } = render(
      savedTab({ widgets: [notesWidget], conversationId: "conversation-1" }),
    );
    expect(screen.getByText("Saved notes")).toBeInTheDocument();
    expect(useImagineStore.getState().conversationId).toBe("conversation-1");
    // The chat panel has moved Falcon to the view's conversation.
    mocks.falcon.currentConversationId = "conversation-1";

    rerender(savedTab({ viewId: OTHER_VIEW_ID, widgets: [] }));

    expect(screen.queryByText("Notes")).not.toBeInTheDocument();
    expect(screen.queryByText("Saved notes")).not.toBeInTheDocument();
    expect(screen.getByText("Imagine with AI")).toBeInTheDocument();
    // A message from here starts a new conversation, not the last view's.
    expect(useImagineStore.getState().conversationId).toBeNull();
    expect(mocks.falcon.setCurrentConversation).toHaveBeenCalledWith(null);

    rerender(
      savedTab({ widgets: [notesWidget], conversationId: "conversation-1" }),
    );
    expect(screen.getByText("Saved notes")).toBeInTheDocument();
    expect(useImagineStore.getState().conversationId).toBe("conversation-1");
  });
});
