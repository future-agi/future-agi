import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import ImagineTab from "../ImagineTab";
import useImagineStore from "../useImagineStore";
import { runAnalysis } from "../useDynamicAnalysis";

const ANALYSIS_URL = "/tracer/imagine-analysis/";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    imagineAnalysis: {
      trigger: "/tracer/imagine-analysis/",
      poll: "/tracer/imagine-analysis/",
    },
  },
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("src/api/project/saved-views", () => ({
  useCreateSavedView: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/falcon-ai/store/useFalconStore", () => ({
  default: { getState: () => ({ messages: [] }) },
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
const traceData = { spans: [], summary: {} };
const summaryWidget = {
  id: "summary",
  type: "markdown",
  title: "Trace summary",
  dynamicAnalysis: { prompt: "Summarize this trace" },
  config: { content: "Initial summary of this trace" },
};

describe("ImagineTab dynamic analysis", () => {
  beforeEach(() => {
    useImagineStore.getState().reset();
    axios.post.mockResolvedValue({ data: { result: { analyses: [] } } });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
    useImagineStore.getState().reset();
  });

  it("shows the initial summary in an unsaved view without running analysis", () => {
    useImagineStore.getState().replaceAll([summaryWidget]);

    render(
      <ImagineTab
        traceId="trace-1"
        projectId="project-1"
        traceData={traceData}
      />,
    );

    expect(
      screen.getByText("Initial summary of this trace"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Analyzing this trace..."),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /rerun/i }),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("asks to save an unsaved view that has no initial summary", () => {
    useImagineStore.getState().replaceAll([{ ...summaryWidget, config: {} }]);

    render(
      <ImagineTab
        traceId="trace-1"
        projectId="project-1"
        traceData={traceData}
      />,
    );

    expect(
      screen.getByText("Save this view to run this analysis on the trace."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Analyzing this trace..."),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("does not show an unsaved view's summary on another trace", () => {
    useImagineStore.getState().replaceAll([summaryWidget]);
    const renderTab = (traceId) => (
      <ImagineTab
        traceId={traceId}
        projectId="project-1"
        traceData={traceData}
      />
    );

    const { rerender } = render(renderTab("trace-1"));
    expect(
      screen.getByText("Initial summary of this trace"),
    ).toBeInTheDocument();

    rerender(renderTab("trace-2"));

    expect(
      screen.queryByText("Initial summary of this trace"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Save this view to run this analysis on the trace."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /rerun/i }),
    ).not.toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();

    // The summary still belongs to the first trace.
    rerender(renderTab("trace-1"));
    expect(
      screen.getByText("Initial summary of this trace"),
    ).toBeInTheDocument();
  });

  it("keeps the summary on its trace after the tab is remounted", () => {
    useImagineStore.getState().replaceAll([summaryWidget]);

    const { unmount } = render(
      <ImagineTab
        traceId="trace-1"
        projectId="project-1"
        traceData={traceData}
      />,
    );
    unmount();

    render(
      <ImagineTab
        traceId="trace-2"
        projectId="project-1"
        traceData={traceData}
      />,
    );

    expect(
      screen.queryByText("Initial summary of this trace"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Save this view to run this analysis on the trace."),
    ).toBeInTheDocument();
  });

  it("does not rerun analysis without a saved view", () => {
    expect(runAnalysis(summaryWidget, "trace-1")).toBe(false);
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("runs analysis for a saved view on a trace with no cached result", async () => {
    vi.useFakeTimers();
    axios.get.mockResolvedValue({
      data: {
        result: {
          analyses: [
            {
              widget_id: "summary",
              status: "completed",
              content: "Fresh summary for trace two",
            },
          ],
        },
      },
    });

    render(
      <ImagineTab
        traceId="trace-2"
        projectId="project-1"
        traceData={traceData}
        readOnly
        savedViewId={VIEW_ID}
        savedWidgets={[summaryWidget]}
      />,
    );

    expect(screen.getByText("Analyzing this trace...")).toBeInTheDocument();
    expect(
      screen.queryByText("Initial summary of this trace"),
    ).not.toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledWith(
      ANALYSIS_URL,
      expect.objectContaining({ saved_view_id: VIEW_ID, trace_id: "trace-2" }),
    );
    expect(axios.post).not.toHaveBeenCalledWith(
      ANALYSIS_URL,
      expect.objectContaining({ saved_view_id: null }),
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });

    expect(axios.get).toHaveBeenCalledWith(ANALYSIS_URL, {
      params: { saved_view_id: VIEW_ID, trace_id: "trace-2" },
    });
    expect(screen.getByText("Fresh summary for trace two")).toBeInTheDocument();
    expect(
      screen.queryByText("Analyzing this trace..."),
    ).not.toBeInTheDocument();
  });
});
