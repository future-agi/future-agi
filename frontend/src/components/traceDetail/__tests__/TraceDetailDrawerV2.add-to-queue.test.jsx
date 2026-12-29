import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  getSavedViews: vi.fn(() => ({ data: undefined })),
  getTraceDetail: vi.fn(() => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", name: "checkout_trace", tags: [] },
      observation_spans: [
        {
          observation_span: {
            id: "span-root",
            trace: "trace-1",
            name: "root_agent",
            observation_type: "agent",
            start_time: "2026-10-14T11:08:13Z",
          },
          children: [
            {
              observation_span: {
                id: "span-child",
                trace: "trace-1",
                name: "child_llm",
                observation_type: "llm",
                start_time: "2026-10-14T11:08:14Z",
              },
              children: [],
            },
          ],
        },
      ],
    },
  })),
  sharedIssueTrace: vi.fn(() => ({ isLoading: false, data: undefined })),
  addToQueueProps: vi.fn(),
  spanPaneProps: vi.fn(),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: (...args) => mocks.getSavedViews(...args),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));

vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: (...args) => mocks.sharedIssueTrace(...args),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));

vi.mock("../DrawerToolbar", () => ({
  default: () => null,
}));

vi.mock("../DrawerHeader", () => ({
  default: () => null,
}));

vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));

vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: (props) => {
      mocks.addToQueueProps(props);
      return null;
    },
  }),
);

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const renderDrawer = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        {...props}
      />
    </QueryClientProvider>,
  );

describe("TraceDetailDrawerV2 AddToQueueDialog sourceType", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.addToQueueProps.mockClear();
    mocks.spanPaneProps.mockClear();
  });

  it("uses sourceType=trace with traceId when opened from traces without initialSpanId", () => {
    renderDrawer();

    const lastCall = mocks.addToQueueProps.mock.lastCall[0];
    expect(lastCall.sourceType).toBe("trace");
    expect(lastCall.sourceIds).toEqual(["trace-1"]);
    expect(lastCall.itemName).toBe("checkout_trace");
    expect(lastCall.projectId).toBe("project-1");
  });

  it("uses sourceType=observation_span when a child span is selected", () => {
    renderDrawer();

    const onSelectSpan = mocks.spanPaneProps.mock.lastCall[0].onSelectSpan;
    act(() => {
      onSelectSpan("span-child");
    });

    const lastCall = mocks.addToQueueProps.mock.lastCall[0];
    expect(lastCall.sourceType).toBe("observation_span");
    expect(lastCall.sourceIds).toEqual(["span-child"]);
    expect(lastCall.itemName).toBe("child_llm");
    expect(lastCall.projectId).toBe("project-1");
  });

  it("uses sourceType=observation_span when opened from spans with initialSpanId set to the root span", () => {
    renderDrawer({ initialSpanId: "span-root" });

    const lastCall = mocks.addToQueueProps.mock.lastCall[0];
    expect(lastCall.sourceType).toBe("observation_span");
    expect(lastCall.sourceIds).toEqual(["span-root"]);
    expect(lastCall.itemName).toBe("root_agent");
    expect(lastCall.projectId).toBe("project-1");
  });
});
