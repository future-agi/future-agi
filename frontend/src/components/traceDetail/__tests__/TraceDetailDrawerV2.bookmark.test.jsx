/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";

// The trace drawer's header carries the same bookmark star as the trace list
// row: it reads the trace's bookmark, toggles it with
// PATCH /tracer/trace/{id}/bookmark/?project_id=..., and refreshes the list
// behind the drawer once the server agrees. Harness from the read-only test;
// the header renders only its extra actions.

const mocks = vi.hoisted(() => ({
  trace: { id: "trace-1", tags: [], bookmarked: false },
  patch: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: Object.assign(
      (...args) => actual.default(...args),
      actual.default,
      { patch: (...args) => mocks.patch(...args) },
    ),
    endpoints: {
      ...actual.endpoints,
      project: {
        ...actual.endpoints.project,
        // Joins the generated contract when the backend endpoint lands.
        bookmarkTrace: (id) => `/tracer/trace/${id}/bookmark/`,
      },
    },
  };
});

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mocks.snackbar(...args),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: mocks.trace,
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "agent",
            observation_type: "agent",
            start_time: "2026-10-14T11:08:13Z",
          },
          children: [],
        },
      ],
    },
  }),
}));

vi.mock("src/components/observeComments/ObserveCommentsButton", () => ({
  default: () => null,
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({
  default: ({ extraActions }) => <div data-testid="header">{extraActions}</div>,
}));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));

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

const ok = (bookmarked) => ({
  data: {
    status: true,
    result: { id: "trace-1", project_id: "project-1", bookmarked },
  },
});

describe("TraceDetailDrawerV2 bookmark star", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.trace = { id: "trace-1", tags: [], bookmarked: false };
    mocks.patch.mockReset();
    mocks.snackbar.mockReset();
  });

  it("bookmarks the open trace and refreshes the list behind it", async () => {
    const user = userEvent.setup();
    const refreshParentGrid = vi.fn();
    mocks.patch.mockResolvedValueOnce(ok(true));
    renderDrawer({ refreshParentGrid });

    const star = screen.getByRole("button", { name: "Bookmark trace" });
    expect(star).toHaveAttribute("aria-pressed", "false");
    await user.click(star);

    expect(mocks.patch).toHaveBeenCalledWith(
      "/tracer/trace/trace-1/bookmark/",
      { bookmarked: true },
      { params: { project_id: "project-1" } },
    );
    await waitFor(() => expect(refreshParentGrid).toHaveBeenCalledTimes(1));
    expect(
      screen.getByRole("button", { name: "Remove bookmark" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("removes a bookmark the trace detail reports", async () => {
    const user = userEvent.setup();
    mocks.trace = { id: "trace-1", tags: [], bookmarked: true };
    mocks.patch.mockResolvedValueOnce(ok(false));
    renderDrawer({ refreshParentGrid: vi.fn() });

    await user.click(screen.getByRole("button", { name: "Remove bookmark" }));

    expect(mocks.patch).toHaveBeenCalledWith(
      "/tracer/trace/trace-1/bookmark/",
      { bookmarked: false },
      { params: { project_id: "project-1" } },
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Bookmark trace" }),
      ).toBeInTheDocument(),
    );
  });

  it("falls back to the list row's bookmark when the detail has none", () => {
    mocks.trace = { id: "trace-1", tags: [] };
    renderDrawer({ bookmarked: true });

    expect(
      screen.getByRole("button", { name: "Remove bookmark" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("reverts and reports a failed toggle without refreshing the list", async () => {
    const user = userEvent.setup();
    const refreshParentGrid = vi.fn();
    let rejectPatch;
    mocks.patch.mockReturnValueOnce(
      new Promise((_, reject) => {
        rejectPatch = reject;
      }),
    );
    renderDrawer({ refreshParentGrid });

    await user.click(screen.getByRole("button", { name: "Bookmark trace" }));
    expect(
      screen.getByRole("button", { name: "Remove bookmark" }),
    ).toBeInTheDocument();

    await act(async () => {
      rejectPatch(new Error("Not found"));
    });

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Bookmark trace" }),
      ).toHaveAttribute("aria-pressed", "false"),
    );
    expect(mocks.snackbar).toHaveBeenCalledWith(expect.any(String), {
      variant: "error",
    });
    expect(refreshParentGrid).not.toHaveBeenCalled();
  });

  it("offers no bookmark when read-only", () => {
    renderDrawer({ readOnly: true });

    expect(
      screen.queryByRole("button", { name: "Bookmark trace" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Remove bookmark" }),
    ).not.toBeInTheDocument();
  });
});
