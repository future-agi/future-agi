import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({ spanPaneProps: vi.fn(), canEdit: true }));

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
  useGetTraceDetail: (traceId) => ({
    isLoading: false,
    data: {
      trace: { id: traceId, tags: [] },
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: traceId,
            name: "search",
            observation_type: "tool",
            start_time: "2026-10-14T11:08:13Z",
          },
          children: [],
        },
      ],
    },
  }),
}));
vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false, data: undefined }),
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: mocks.canEdit, canDelete: mocks.canEdit }),
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const TRACE = "00000000-0000-4000-8000-000000000001";

const openMenu = (props) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId={TRACE}
        open
        onClose={vi.fn()}
        projectId="project-1"
        {...props}
      />
    </QueryClientProvider>,
  );
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  act(() => {
    mocks.spanPaneProps.mock.lastCall[0].onAction("_open", anchor);
  });
  return screen.getByRole("menu");
};

describe("TraceDetailDrawerV2 'Inspect Tree in ATQL' action", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    window.history.pushState({}, "", "/");
    mocks.spanPaneProps.mockClear();
    mocks.canEdit = true;
  });

  it.each([true, false])(
    "opens the trace's tree in SQL Bench (may edit: %s)",
    (canEdit) => {
      mocks.canEdit = canEdit;
      const menu = openMenu();
      fireEvent.click(
        within(menu).getByRole("menuitem", { name: "Inspect Tree in ATQL" }),
      );
      expect(window.location.pathname).toBe(
        "/dashboard/observe/project-1/query",
      );
      expect(window.location.search).toBe(`?dialect=atql&trace=${TRACE}`);
    },
  );

  it.each([
    ["without a project", { projectId: undefined }],
    ["for an ID that could not be put in a query", { traceId: "x' OR 1" }],
  ])("is not offered %s", (_name, props) => {
    const menu = openMenu(props);
    expect(
      within(menu).queryByRole("menuitem", { name: "Inspect Tree in ATQL" }),
    ).not.toBeInTheDocument();
  });
});
