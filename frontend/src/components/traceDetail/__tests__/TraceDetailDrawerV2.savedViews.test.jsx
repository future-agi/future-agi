import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "src/utils/test-utils";

// The trace drawer keeps its display in this browser under this key; it is
// the only default the drawer reads back on mount.
const STORAGE_KEY = "trace-view-default-project-1";

const mocks = vi.hoisted(() => ({
  getSavedViews: vi.fn(),
  getTraceDetail: vi.fn(),
  toolbarProps: vi.fn(),
  displayProps: vi.fn(),
  createView: vi.fn(),
  createPending: { current: false },
  updateView: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: (...args) => mocks.getSavedViews(...args),
  useCreateSavedView: () => ({
    mutate: mocks.createView,
    isPending: mocks.createPending.current,
  }),
  useUpdateSavedView: () => ({ mutate: mocks.updateView }),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useAuthContext: () => ({ user: { id: "user-1" }, authenticated: true }),
  useSafeAuthContext: () => ({ user: { id: "user-1" }, authenticated: true }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (props) => {
    mocks.displayProps(props);
    return null;
  },
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));

vi.mock("../DrawerToolbar", () => ({
  default: (props) => {
    mocks.toolbarProps(props);
    return null;
  },
}));

vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const TRACE = {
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
};

// The Observe traces list's own "Default View" (list-shaped config).
const LIST_DEFAULT_VIEW = {
  id: "view-list-default",
  name: "Default View",
  tab_type: "traces",
  visibility: "personal",
  created_by: { id: "user-1" },
  config: { columns: [{ id: "latency", hide: false }], filters: [] },
};

const OWN_DRAWER_VIEW = {
  id: "view-drawer-1",
  name: "View 1",
  tab_type: "trace_drawer",
  visibility: "personal",
  created_by: { id: "user-1" },
  config: {
    display: { viewMode: "timeline" },
    filters: [],
  },
};

const OWN_DRAWER_DEFAULT = {
  id: "view-drawer-default",
  name: "Drawer default",
  tab_type: "trace_drawer",
  visibility: "personal",
  created_by: { id: "user-1" },
  config: { display: { viewMode: "tree" }, filters: [] },
};

const TEAMMATE_DRAWER_VIEW = {
  id: "view-team-1",
  name: "Team view",
  tab_type: "trace_drawer",
  visibility: "project",
  created_by: { id: "user-2" },
  config: { display: { viewMode: "timeline" }, filters: [] },
};

const NO_VIEWS = { data: { custom_views: [] } };
const WITH_LIST_DEFAULT = { data: { custom_views: [LIST_DEFAULT_VIEW] } };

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

const lastDisplay = () => mocks.displayProps.mock.lastCall[0];

describe("TraceDetailDrawerV2 views stay in the drawer", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    localStorage.clear();
    mocks.getSavedViews.mockReset();
    mocks.getSavedViews.mockReturnValue(NO_VIEWS);
    mocks.getTraceDetail.mockReset();
    mocks.getTraceDetail.mockReturnValue(TRACE);
    mocks.toolbarProps.mockClear();
    mocks.displayProps.mockClear();
    mocks.createView.mockReset();
    mocks.createPending.current = false;
    mocks.updateView.mockReset();
  });

  it("shares only a trace_drawer view, never the list's own Default View", () => {
    mocks.getSavedViews.mockReturnValue(WITH_LIST_DEFAULT);
    renderDrawer();

    const display = lastDisplay();
    expect(display.hideSetDefault).toBe(false);
    expect(display.onSetDefaultView).toEqual(expect.any(Function));

    act(() => display.onSetDefaultView());

    // Nothing touches the list default; a drawer-typed project view is made.
    expect(mocks.updateView).not.toHaveBeenCalled();
    expect(mocks.createView).toHaveBeenCalledTimes(1);
    const [payload] = mocks.createView.mock.calls[0];
    expect(payload).toMatchObject({
      project_id: "project-1",
      name: "Drawer default",
      tab_type: "trace_drawer",
      visibility: "project",
    });
    expect(payload.config).toMatchObject({
      display: expect.objectContaining({ viewMode: "tree" }),
      filters: [],
    });
  });

  it("adopts the user's own 'Drawer default' view when sharing from the Trace tab", () => {
    mocks.getSavedViews.mockReturnValue({
      data: { custom_views: [LIST_DEFAULT_VIEW, OWN_DRAWER_DEFAULT] },
    });
    renderDrawer();

    act(() => lastDisplay().onSetDefaultView());

    expect(mocks.createView).not.toHaveBeenCalled();
    expect(mocks.updateView).toHaveBeenCalledTimes(1);
    const [payload] = mocks.updateView.mock.calls[0];
    expect(payload).toMatchObject({
      id: "view-drawer-default",
      visibility: "project",
    });
    expect(payload.id).not.toBe(LIST_DEFAULT_VIEW.id);
  });

  it("shares the active trace_drawer tab by patching that view to the project", () => {
    mocks.getSavedViews.mockReturnValue({
      data: { custom_views: [LIST_DEFAULT_VIEW, OWN_DRAWER_VIEW] },
    });
    renderDrawer();

    act(() => mocks.toolbarProps.mock.lastCall[0].onTabChange("view-drawer-1"));
    act(() => lastDisplay().onSetDefaultView());

    expect(mocks.createView).not.toHaveBeenCalled();
    const shareCall = mocks.updateView.mock.calls.find(
      ([payload]) => payload.visibility === "project",
    );
    expect(shareCall[0]).toMatchObject({ id: "view-drawer-1" });
  });

  it("offers '+' that creates a personal trace_drawer view with a unique name", () => {
    mocks.getSavedViews.mockReturnValue({
      data: { custom_views: [LIST_DEFAULT_VIEW, OWN_DRAWER_VIEW] },
    });
    renderDrawer();

    const toolbar = mocks.toolbarProps.mock.lastCall[0];
    expect(toolbar.onCreateTab).toEqual(expect.any(Function));
    expect(toolbar.onCreateImagineTab).toEqual(expect.any(Function));
    expect(toolbar.readOnly).toBe(false);

    act(() => toolbar.onCreateTab());

    expect(mocks.updateView).not.toHaveBeenCalled();
    expect(mocks.createView).toHaveBeenCalledTimes(1);
    const [payload] = mocks.createView.mock.calls[0];
    expect(payload).toMatchObject({
      project_id: "project-1",
      name: "View 2",
      tab_type: "trace_drawer",
      visibility: "personal",
    });
    expect(payload.config.display).toEqual(
      expect.objectContaining({ viewMode: "tree", showAgentGraph: true }),
    );
  });

  it("switches to the created view", () => {
    renderDrawer();
    mocks.createView.mockImplementation((_payload, opts) =>
      opts.onSuccess({ data: { result: { id: "view-new" } } }),
    );

    act(() => mocks.toolbarProps.mock.lastCall[0].onCreateTab());

    expect(mocks.toolbarProps.mock.lastCall[0].activeTabId).toBe("view-new");
  });

  it("shows trace_drawer views as tabs but not the list's own views", () => {
    mocks.getSavedViews.mockReturnValue({
      data: { custom_views: [LIST_DEFAULT_VIEW, OWN_DRAWER_VIEW] },
    });
    renderDrawer();

    const ids = mocks.toolbarProps.mock.lastCall[0].tabs.map((t) => t.id);
    expect(ids).toEqual(["trace", "view-drawer-1"]);
  });

  it("never shares a teammate's view: it adopts the user's own 'Drawer default' instead", () => {
    mocks.getSavedViews.mockReturnValue({
      data: { custom_views: [TEAMMATE_DRAWER_VIEW] },
    });
    renderDrawer();

    act(() => mocks.toolbarProps.mock.lastCall[0].onTabChange("view-team-1"));
    act(() => lastDisplay().onSetDefaultView());

    const touched = [...mocks.updateView.mock.calls, ...mocks.createView.mock.calls]
      .map(([payload]) => payload.id)
      .filter(Boolean);
    expect(touched).not.toContain("view-team-1");
    expect(mocks.createView).toHaveBeenCalledTimes(1);
    expect(mocks.createView.mock.calls[0][0]).toMatchObject({
      name: "Drawer default",
      tab_type: "trace_drawer",
      visibility: "project",
    });
  });

  it("offers neither '+' nor Share without a project", () => {
    renderDrawer({ projectId: undefined });

    expect(mocks.toolbarProps.mock.lastCall[0].onCreateTab).toBeUndefined();
    expect(mocks.displayProps.mock.lastCall[0].onSetDefaultView).toBeUndefined();
  });

  it("marks '+' as pending while a create is in flight", () => {
    mocks.createPending.current = true;
    renderDrawer();

    expect(mocks.toolbarProps.mock.lastCall[0].createTabPending).toBe(true);
  });

  it("falls back to the first free 'Drawer default N' when another view has that name", () => {
    mocks.getSavedViews.mockReturnValue({
      data: {
        custom_views: [
          { ...LIST_DEFAULT_VIEW, id: "v-a", name: "Drawer default" },
          { ...LIST_DEFAULT_VIEW, id: "v-b", name: "Drawer default 2" },
        ],
      },
    });
    renderDrawer();

    act(() => lastDisplay().onSetDefaultView());

    expect(mocks.createView).toHaveBeenCalledTimes(1);
    expect(mocks.createView.mock.calls[0][0]).toMatchObject({
      name: "Drawer default 3",
      tab_type: "trace_drawer",
    });
    expect(mocks.updateView).not.toHaveBeenCalled();
  });

  it("keeps display changes as the default the drawer reads back", () => {
    renderDrawer();

    act(() => lastDisplay().onToggleAgentGraph());

    expect(JSON.parse(localStorage.getItem(STORAGE_KEY))).toMatchObject({
      viewMode: "tree",
      showAgentGraph: false,
      filters: [],
    });
    expect(mocks.createView).not.toHaveBeenCalled();
    expect(mocks.updateView).not.toHaveBeenCalled();
  });
});
