// The trace drawer header carries the trace's comment count; it opens the
// trace's comment thread.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  getTraceDetail: vi.fn(() => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", tags: [] },
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "bookstore_agent",
            observation_type: "agent",
            start_time: "2026-10-14T11:08:13Z",
          },
          children: [],
        },
      ],
    },
  })),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mocks.get(...args),
    },
  };
});

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));
vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false, data: undefined }),
}));
vi.mock("src/contexts/OrganizationContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/annotation-queues/annotation-queues", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrgMembersInfinite: () => ({ data: [], isLoading: false }),
}));
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const COMMENT = {
  id: "c1",
  target_type: "trace",
  target_id: "trace-1",
  body: "Latency spike starts at the retriever",
  author: { id: "u-asha", name: "Asha Rao", email: "asha@acme.ai" },
  mentioned_users: [],
  created_at: "2026-11-01T10:00:00Z",
  can_delete: false,
};

const renderDrawer = (props) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        {...props}
      />
    </QueryClientProvider>,
  );

describe("TraceDetailDrawerV2 comments", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.get.mockReset();
    mocks.get.mockImplementation((url) => {
      if (String(url).includes("/tracer/observe-comments/counts/")) {
        return Promise.resolve({
          data: { status: true, result: { counts: { "trace-1": 4 } } },
        });
      }
      if (String(url).includes("/tracer/observe-comments/")) {
        return Promise.resolve({
          data: { status: true, result: { comments: [COMMENT], count: 1 } },
        });
      }
      return Promise.resolve({ data: { status: true, result: null } });
    });
  });

  it("shows the trace's comment count in the header", async () => {
    renderDrawer();
    const button = await screen.findByTestId("observe-comments-button-trace");
    expect(await screen.findByRole("button", { name: "4 comments" })).toBe(
      button,
    );
    expect(button).toHaveTextContent("4");
    expect(mocks.get).toHaveBeenCalledWith(
      "/tracer/observe-comments/counts/",
      {
        params: {
          project_id: "project-1",
          target_type: "trace",
          target_ids: "trace-1",
        },
      },
    );
  });

  it("opens the trace's thread in a side panel", async () => {
    renderDrawer();
    fireEvent.click(await screen.findByRole("button", { name: "4 comments" }));
    const drawer = await screen.findByTestId("observe-comments-drawer");
    expect(await within(drawer).findByText("Asha Rao")).toBeInTheDocument();
    expect(
      within(drawer).getByText("Latency spike starts at the retriever"),
    ).toBeInTheDocument();
  });

  it("leaves comments out of a read-only drawer", () => {
    renderDrawer({ readOnly: true });
    expect(
      screen.queryByTestId("observe-comments-button-trace"),
    ).not.toBeInTheDocument();
  });
});
