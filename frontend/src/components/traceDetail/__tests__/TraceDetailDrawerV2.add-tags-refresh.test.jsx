import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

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
          children: [],
        },
      ],
    },
  })),
  sharedIssueTrace: vi.fn(() => ({ isLoading: false, data: undefined })),
  addTagsProps: vi.fn(),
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

vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));
vi.mock("../AddTagsPopover", () => ({
  default: (props) => {
    mocks.addTagsProps(props);
    return null;
  },
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

describe("TraceDetailDrawerV2 AddTagsPopover grid refresh", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.addTagsProps.mockClear();
  });

  it("refreshes the parent grid when AddTagsPopover succeeds", () => {
    const refreshParentGrid = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TraceDetailDrawerV2
          traceId="trace-1"
          open
          onClose={vi.fn()}
          projectId="project-1"
          refreshParentGrid={refreshParentGrid}
        />
      </QueryClientProvider>,
    );

    const lastCall = mocks.addTagsProps.mock.lastCall[0];
    expect(typeof lastCall.onSuccess).toBe("function");
    lastCall.onSuccess();
    expect(refreshParentGrid).toHaveBeenCalledTimes(1);
  });
});
