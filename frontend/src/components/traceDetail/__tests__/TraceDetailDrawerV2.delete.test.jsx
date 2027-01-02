import React from "react";
import { act } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

// The trace drawer's Delete: the header gets the trash handler only when the
// drawer can act on a trace of a project, the role decides whether it is
// enabled, and a delete refreshes the list and closes the drawer.
const mocks = vi.hoisted(() => ({
  canDelete: vi.fn(() => true),
  headerProps: vi.fn(),
  dialogProps: vi.fn(),
  getTraceDetail: vi.fn(() => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", name: "checkout", tags: [] },
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "checkout",
            observation_type: "agent",
            start_time: "2026-10-14T11:08:13Z",
          },
          children: [],
        },
      ],
    },
  })),
}));

vi.mock("../traceDelete", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanDeleteTraces: () => mocks.canDelete(),
}));

vi.mock("../DeleteTracesDialog", () => ({
  default: (props) => {
    mocks.dialogProps(props);
    return null;
  },
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("../DrawerToolbar", () => ({ default: () => null }));

vi.mock("../SpanDetailPane", () => ({ default: () => null }));

vi.mock("../DrawerHeader", () => ({
  default: (props) => {
    mocks.headerProps(props);
    return null;
  },
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";
import { TRACE_DELETE_NOTICE } from "../traceDelete";

const renderDrawer = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        allowDelete
        {...props}
      />
    </QueryClientProvider>,
  );

const header = () => mocks.headerProps.mock.lastCall[0];
const dialog = () => mocks.dialogProps.mock.lastCall?.[0];

describe("TraceDetailDrawerV2 delete", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.canDelete.mockReset();
    mocks.canDelete.mockReturnValue(true);
    mocks.headerProps.mockClear();
    mocks.dialogProps.mockClear();
  });

  it("opens the delete dialog for this trace from the header", () => {
    renderDrawer();

    expect(header().onDelete).toEqual(expect.any(Function));
    expect(header().canDelete).toBe(true);
    expect(dialog().open).toBe(false);

    act(() => header().onDelete());

    expect(dialog()).toMatchObject({
      open: true,
      projectId: "project-1",
      traceIds: ["trace-1"],
      traceName: "checkout",
    });
  });

  it("refreshes the list and closes the drawer after a delete", () => {
    const onClose = vi.fn();
    const refreshParentGrid = vi.fn();
    renderDrawer({ onClose, refreshParentGrid });

    act(() => header().onDelete());
    act(() => dialog().onDeleted({ deleted_count: 1 }));

    expect(refreshParentGrid).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(dialog().open).toBe(false);
  });

  it("reads the list again but stays open when the outcome is unknown", () => {
    const onClose = vi.fn();
    const refreshParentGrid = vi.fn();
    renderDrawer({ onClose, refreshParentGrid });

    act(() => header().onDelete());
    act(() => dialog().onOutcomeUnknown());

    expect(refreshParentGrid).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(dialog().open).toBe(false);
  });

  it("keeps the drawer open when the dialog is dismissed", () => {
    const onClose = vi.fn();
    renderDrawer({ onClose });

    act(() => header().onDelete());
    act(() => dialog().onClose());

    expect(dialog().open).toBe(false);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("shows the action disabled, with the notice, to a Viewer", () => {
    mocks.canDelete.mockReturnValue(false);
    renderDrawer();

    expect(header().onDelete).toEqual(expect.any(Function));
    expect(header().canDelete).toBe(false);
    expect(header().deleteDisabledReason).toBe(TRACE_DELETE_NOTICE);
  });

  it("offers no delete unless the host turns it on", () => {
    renderDrawer({ allowDelete: false });

    expect(header().onDelete).toBeUndefined();
    expect(mocks.dialogProps).not.toHaveBeenCalled();
  });

  it("offers no delete when read-only or outside a project", () => {
    renderDrawer({ readOnly: true });
    expect(header().onDelete).toBeUndefined();
    expect(mocks.dialogProps).not.toHaveBeenCalled();

    mocks.headerProps.mockClear();
    renderDrawer({ projectId: undefined });
    expect(header().onDelete).toBeUndefined();
    expect(mocks.dialogProps).not.toHaveBeenCalled();
  });
});
