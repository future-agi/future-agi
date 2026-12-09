import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import {
  projectId,
  spanImage,
} from "src/components/attachments/__tests__/fixtures";

const callRecording = spanImage(0, {
  reference: {
    modality: "audio",
    mime_type: "audio/ogg",
    purpose: "conversation_recording",
  },
});

// A LiveKit-shaped call: the session below the conversation root carries
// the given attachments.
const callTree = (attachments) => [
  {
    observation_span: {
      id: "root-1",
      trace: "trace-1",
      name: "job_entrypoint",
      observation_type: "conversation",
      start_time: "2026-11-22T10:00:00Z",
    },
    children: [
      {
        observation_span: {
          id: "session-1",
          trace: "trace-1",
          parent_span_id: "root-1",
          name: "agent_session",
          observation_type: "unknown",
          start_time: "2026-11-22T10:00:00Z",
          attachments,
        },
        children: [],
      },
    ],
  },
];

const mocks = vi.hoisted(() => ({
  spans: [],
  toolbar: vi.fn(),
  header: vi.fn(),
  spanPane: vi.fn(),
  callPanel: vi.fn(),
  createView: vi.fn(),
  updateView: vi.fn(),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: mocks.createView }),
  useUpdateSavedView: () => ({ mutate: mocks.updateView }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", tags: [] },
      observation_spans: mocks.spans,
    },
  }),
}));
vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false, data: undefined }),
}));
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../DrawerToolbar", () => ({
  default: (props) => {
    mocks.toolbar(props);
    return null;
  },
}));
vi.mock("../DrawerHeader", () => ({
  default: (props) => {
    mocks.header(props);
    return null;
  },
}));
vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPane(props);
    return <div data-testid="span-detail" />;
  },
}));
vi.mock("../TraceLeftPanel", () => ({
  default: () => <div data-testid="trace-tree" />,
}));
vi.mock("../TraceCallPanel", () => ({
  default: (props) => {
    mocks.callPanel(props);
    return <div data-testid="voice-left-panel" />;
  },
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const renderDrawer = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId={projectId}
        {...props}
      />
    </QueryClientProvider>,
  );

// The props each mocked child received on its latest render.
const toolbar = () => mocks.toolbar.mock.lastCall[0];
const header = () => mocks.header.mock.lastCall[0];
const spanPane = () => mocks.spanPane.mock.lastCall[0];
const callPanel = () => mocks.callPanel.mock.lastCall[0];
const tabIds = () => toolbar().tabs.map((tab) => tab.id);
const openTab = (id) => act(() => toolbar().onTabChange(id));

describe("TraceDetailDrawerV2 Conversation view", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.spans = callTree([callRecording]);
    Object.values(mocks).forEach((mock) => mock?.mockClear?.());
  });

  it("pins a Conversation tab beside Trace for a call recorded as an attachment", () => {
    renderDrawer();

    expect(tabIds()).toEqual(["trace", "conversation"]);
    expect(toolbar().activeTabId).toBe("trace");
    expect(screen.getByTestId("trace-tree")).toBeInTheDocument();
    expect(screen.queryByTestId("voice-left-panel")).toBeNull();
    // The call recording belongs to the Conversation view, not the span pane.
    expect(spanPane().callRecording).toBe(true);
  });

  it("replaces the trace tree with the Voice Observability panel and keeps span detail on the right", () => {
    renderDrawer();

    openTab("conversation");

    expect(toolbar().activeTabId).toBe("conversation");
    expect(toolbar().hideFilter).toBe(true);
    expect(toolbar().hideDisplay).toBe(true);
    expect(
      screen.getByRole("region", { name: "Conversation" }),
    ).toContainElement(screen.getByTestId("voice-left-panel"));
    expect(callPanel()).toEqual({
      traceId: "trace-1",
      projectId,
      spans: mocks.spans,
      onSelectSpan: expect.any(Function),
    });
    expect(screen.queryByTestId("trace-tree")).toBeNull();
    expect(screen.getByTestId("span-detail")).toBeInTheDocument();

    openTab("trace");

    expect(toolbar().activeTabId).toBe("trace");
    expect(screen.getByTestId("trace-tree")).toBeInTheDocument();
    expect(screen.queryByTestId("voice-left-panel")).toBeNull();
    // The Conversation view is not a saved view and never writes one.
    expect(mocks.createView).not.toHaveBeenCalled();
    expect(mocks.updateView).not.toHaveBeenCalled();
  });

  it("gives the panel the whole tree and opens the span it selects on the right", () => {
    renderDrawer();
    expect(header().navigationShortcuts).toBe(true);

    openTab("conversation");

    expect(callPanel().spans).toBe(mocks.spans);
    // The transcript owns J/K while it is shown; Esc still closes.
    expect(header().navigationShortcuts).toBe(false);

    act(() => callPanel().onSelectSpan("session-1"));
    expect(spanPane().entry.observation_span.id).toBe("session-1");

    // Selecting the same span again keeps its detail open: no toggle.
    act(() => callPanel().onSelectSpan("session-1"));
    expect(screen.getByTestId("span-detail")).toBeInTheDocument();
    expect(spanPane().entry.observation_span.id).toBe("session-1");

    openTab("trace");
    expect(header().navigationShortcuts).toBe(true);
  });

  it("opens a span the saved type filter hides, timed from the whole call", () => {
    // A saved default filter that matches no span of this call.
    const key = `trace-view-default-${projectId}`;
    localStorage.setItem(key, JSON.stringify({ spanTypeFilter: ["llm"] }));
    try {
      renderDrawer();
      openTab("conversation");

      expect(callPanel().spans).toBe(mocks.spans);
      act(() => callPanel().onSelectSpan("session-1"));

      expect(screen.getByTestId("span-detail")).toBeInTheDocument();
      const pane = spanPane();
      expect(pane.entry.observation_span.id).toBe("session-1");
      expect(pane.allSpans).toBe(mocks.spans);
      expect(pane.traceStartTime).toBe("2026-11-22T10:00:00Z");
    } finally {
      localStorage.removeItem(key);
    }
  });

  it("adds nothing for a call with no attached recording (Vapi, Retell)", () => {
    mocks.spans = callTree([]);
    renderDrawer();

    expect(tabIds()).toEqual(["trace"]);
    expect(spanPane().callRecording).toBe(false);
  });

  it.each([
    ["read-only", { readOnly: true }],
    ["shared", { sharedToken: "share-token" }],
    ["unscoped", { projectId: "project-1" }],
  ])("adds nothing to a %s drawer", (_, props) => {
    renderDrawer(props);

    expect(tabIds()).toEqual(["trace"]);
  });
});
