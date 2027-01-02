import React from "react";
import { act } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";

// "Set default for everyone" in the trace drawer: it is kept apart from the
// trace list's saved views, and the drawer of every member takes it over
// unless that member has changed the display.
const mocks = vi.hoisted(() => ({
  views: { current: undefined },
  displayProps: vi.fn(),
  createView: vi.fn(),
  updateView: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.snackbar,
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member", user: { id: "user-1" } }),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: (projectId) => ({
    data:
      projectId && mocks.views.current
        ? { custom_views: mocks.views.current }
        : undefined,
  }),
  useCreateSavedView: () => ({ mutate: mocks.createView }),
  useUpdateSavedView: () => ({ mutate: mocks.updateView }),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", tags: [] },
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
        ...["OK", "ERROR"].map((status) => ({
          observation_span: {
            id: `tool-${status}`,
            trace: "trace-1",
            name: `tool ended ${status}`,
            observation_type: "tool",
            status,
            start_time: "2026-10-14T11:08:14Z",
          },
          children: [],
        })),
      ],
    },
  }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (props) => {
    mocks.displayProps(props);
    return null;
  },
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));

import {
  buildCreateSavedViewPayload,
  buildUpdateSavedViewPayload,
} from "src/api/project/saved-views";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const drawer = (props) => (
  <QueryClientProvider client={new QueryClient()}>
    <TraceDetailDrawerV2
      traceId="trace-1"
      open
      onClose={vi.fn()}
      projectId="project-1"
      {...props}
    />
  </QueryClientProvider>
);

const panel = () => mocks.displayProps.mock.lastCall[0];

const COST_ON = {
  latency: true,
  tokens: true,
  cost: true,
  evals: false,
  annotations: false,
  events: false,
};

// Saved views as the list endpoint returns them.
const view = (overrides) => ({
  id: "view-1",
  name: "Default trace drawer view",
  tab_type: "trace_drawer",
  visibility: "project",
  position: 1,
  config: {
    display: {
      viewMode: "timeline",
      spanTypeFilter: null,
      visibleMetrics: COST_ON,
      showAgentGraph: false,
    },
    filters: [],
  },
  created_by: { id: "user-2", name: "Sam", email: "sam@example.com" },
  updated_at: "2026-12-20T10:00:00Z",
  ...overrides,
});
const listDefault = view({
  id: "list-default",
  name: "Default View",
  tab_type: "traces",
  config: { display: { viewMode: "graph" }, filters: [] },
  created_by: { id: "user-1", name: "Ann", email: "ann@example.com" },
});

describe("TraceDetailDrawerV2 default for everyone", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    localStorage.clear();
    mocks.views.current = [];
    mocks.displayProps.mockClear();
    mocks.createView.mockReset();
    mocks.updateView.mockReset();
    mocks.snackbar.mockReset();
  });

  it("never touches the person's Default View of the trace list", () => {
    mocks.views.current = [listDefault];
    render(drawer());

    act(() => panel().onSetDefaultView());

    expect(mocks.updateView).not.toHaveBeenCalled();
    expect(mocks.createView).toHaveBeenCalledTimes(1);
    expect(mocks.createView.mock.calls[0][0]).toMatchObject({
      project_id: "project-1",
      name: "Default trace drawer view",
      tab_type: "trace_drawer",
      visibility: "project",
      config: { display: { viewMode: "tree", showAgentGraph: true } },
    });
  });

  it("updates the person's own drawer default, not a teammate's", () => {
    mocks.views.current = [
      listDefault,
      view(),
      view({ id: "mine", created_by: { id: "user-1" } }),
    ];
    render(drawer());

    act(() => panel().onSetDefaultView());

    expect(mocks.createView).not.toHaveBeenCalled();
    expect(mocks.updateView.mock.calls[0][0]).toMatchObject({
      id: "mine",
      visibility: "project",
    });
  });

  it("opens with the default a teammate set, which may arrive after the drawer", () => {
    mocks.views.current = undefined;
    const { rerender } = render(drawer());
    expect(panel().viewMode).toBe("tree");

    mocks.views.current = [listDefault, view()];
    rerender(drawer());

    expect(panel().viewMode).toBe("timeline");
    expect(panel().visibleMetrics).toEqual(COST_ON);
    expect(panel().showAgentGraph).toBe(false);
  });

  it("uses the default set last when several members set one", () => {
    mocks.views.current = [
      view({ updated_at: "2026-12-21T10:00:00Z" }),
      view({
        id: "older",
        updated_at: "2026-12-01T10:00:00Z",
        config: { display: { viewMode: "graph" }, filters: [] },
      }),
    ];
    render(drawer());

    expect(panel().viewMode).toBe("timeline");
  });

  it("keeps a display the person chose, also when the default changes", () => {
    localStorage.setItem(
      "trace-view-default-project-1",
      JSON.stringify({ viewMode: "graph", visibleMetrics: COST_ON }),
    );
    mocks.views.current = [view()];
    render(drawer());

    expect(panel().viewMode).toBe("graph");
  });

  it("follows a newer default until the person changes the display", () => {
    mocks.views.current = [view()];
    const first = render(drawer());
    expect(panel().viewMode).toBe("timeline");
    first.unmount();

    const newer = view({
      updated_at: "2026-12-22T10:00:00Z",
      config: { display: { viewMode: "graph" }, filters: [] },
    });
    mocks.views.current = [newer];
    const second = render(drawer());
    expect(panel().viewMode).toBe("graph");

    // A change in the open drawer stays, here and at the next opening.
    act(() => panel().onViewModeChange("tree"));
    expect(panel().viewMode).toBe("tree");
    second.unmount();
    render(drawer());
    expect(panel().viewMode).toBe("tree");
  });

  it("resets to the default for everyone", () => {
    mocks.views.current = [view()];
    render(drawer());
    act(() => panel().onViewModeChange("graph"));

    act(() => panel().onResetView());

    expect(panel().viewMode).toBe("timeline");
    expect(panel().visibleMetrics).toEqual(COST_ON);
  });

  it("does not read drawer settings an older release saved as a list view", () => {
    // Older releases wrote the drawer's display into the list's Default View.
    mocks.views.current = [
      view({ id: "old", name: "Default View", tab_type: "traces" }),
    ];
    render(drawer());

    expect(panel().viewMode).toBe("tree");
  });

  it("does not take over anything in a read-only drawer", () => {
    mocks.views.current = [view()];
    render(drawer({ readOnly: true }));

    expect(panel().viewMode).toBe("tree");
  });

  it("follows a teammate's later default after setting one", () => {
    render(drawer()).unmount();
    localStorage.setItem(
      "trace-view-default-project-1",
      JSON.stringify({ viewMode: "graph" }),
    );
    const mine = render(drawer());
    mocks.createView.mockImplementation((_payload, { onSuccess }) =>
      onSuccess({
        data: { result: { id: "mine", updated_at: "2026-12-20T09:00:00Z" } },
      }),
    );
    act(() => panel().onSetDefaultView());
    expect(mocks.snackbar).toHaveBeenCalledWith(
      "View set as default for everyone",
      { variant: "success" },
    );
    mine.unmount();

    mocks.views.current = [view()];
    render(drawer());
    expect(panel().viewMode).toBe("timeline");
  });

  describe("with span filters", () => {
    // A row as the drawer's filter panel applies it.
    const failedOnly = {
      field: "status",
      fieldName: "Status",
      fieldType: "categorical",
      operator: "equals",
      value: ["ERROR"],
    };
    // What the request carries once the real hooks have built it.
    const sentConfig = (mutate, build) =>
      JSON.parse(JSON.stringify(build(mutate.mock.calls[0][0]))).config;
    const withFilters = (filters) => ({
      display: { ...view().config.display, filters },
    });

    it("shares the filter that is active, and a teammate's drawer opens with it", () => {
      localStorage.setItem(
        "trace-view-default-project-1",
        JSON.stringify({ viewMode: "timeline", filters: [failedOnly] }),
      );
      const mine = render(drawer());
      act(() => panel().onSetDefaultView());
      const config = sentConfig(mocks.createView, buildCreateSavedViewPayload);
      expect(config.display.filters).toEqual([failedOnly]);
      mine.unmount();

      localStorage.clear();
      mocks.views.current = [view({ config })];
      render(drawer());
      expect(panel().viewMode).toBe("timeline");
      expect(screen.getByText("ERROR")).toBeInTheDocument();
    });

    // The operators the filter panel sends for "is" / "is not" on a value list.
    it.each([
      ["equals", "tool ended OK", "tool ended ERROR"],
      ["in", "tool ended OK", "tool ended ERROR"],
      ["not_equals", "tool ended ERROR", "tool ended OK"],
      ["not_in", "tool ended ERROR", "tool ended OK"],
    ])(
      "shows a teammate the spans a shared '%s OK' filter keeps",
      (operator, kept, hidden) => {
        mocks.views.current = [
          view({
            config: withFilters([{ ...failedOnly, operator, value: ["OK"] }]),
          }),
        ];
        render(drawer());

        expect(screen.getByText(kept)).toBeInTheDocument();
        expect(screen.queryByText(hidden)).toBeNull();
      },
    );

    it("shares it too when the default is set again", () => {
      localStorage.setItem(
        "trace-view-default-project-1",
        JSON.stringify({ filters: [failedOnly] }),
      );
      mocks.views.current = [view({ created_by: { id: "user-1" } })];
      render(drawer());
      act(() => panel().onSetDefaultView());
      const config = sentConfig(mocks.updateView, buildUpdateSavedViewPayload);
      expect(config.display.filters).toEqual([failedOnly]);
    });

    it("brings the shared filter back on a reset", () => {
      mocks.views.current = [view({ config: withFilters([failedOnly]) })];
      render(drawer());
      fireEvent.click(screen.getByText("Clear"));
      expect(screen.queryByText("ERROR")).toBeNull();

      act(() => panel().onResetView());
      expect(screen.getByText("ERROR")).toBeInTheDocument();
    });

    it("leaves the person's own filter alone on a reset to a default without one", () => {
      localStorage.setItem(
        "trace-view-default-project-1",
        JSON.stringify({ filters: [failedOnly] }),
      );
      mocks.views.current = [view()];
      render(drawer());
      act(() => panel().onResetView());
      expect(panel().viewMode).toBe("timeline");
      expect(screen.getByText("ERROR")).toBeInTheDocument();
    });

    it("opens although another client stored rows the drawer cannot show", () => {
      mocks.views.current = [
        view({
          config: withFilters([
            null,
            "status",
            { field: "tags", operator: "contains", value: { team: "a" } },
            failedOnly,
          ]),
        }),
      ];
      const { unmount } = render(drawer());
      expect(panel().viewMode).toBe("timeline");
      expect(screen.getByText("ERROR")).toBeInTheDocument();
      expect(screen.queryByText("tags")).toBeNull();
      unmount();

      localStorage.clear();
      mocks.views.current = [view({ config: withFilters("status") })];
      render(drawer());
      expect(panel().viewMode).toBe("timeline");
    });
  });
});
