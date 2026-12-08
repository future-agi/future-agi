import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import useImagineStore from "src/components/imagine/useImagineStore";

const mocks = vi.hoisted(() => {
  const savedViews = {
    custom_views: [
      {
        id: "view-a",
        name: "View A",
        tab_type: "imagine",
        config: {
          widgets: [
            { id: "a-latency", type: "markdown", title: "Latency" },
            { id: "a-cost", type: "markdown", title: "Cost" },
          ],
        },
      },
      {
        id: "view-b",
        name: "View B",
        tab_type: "imagine",
        config: {
          widgets: [{ id: "b-errors", type: "table", title: "Errors" }],
        },
      },
    ],
  };
  const state = {
    initialSavedViews: savedViews,
    // What the saved-views list returns; a saved view replaces it.
    savedViews,
    createSavedView: vi.fn(),
    toolbarProps: vi.fn(),
  };
  state.getSavedViews = vi.fn(() => ({ data: state.savedViews }));
  state.getTraceDetail = vi.fn(() => ({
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
      ],
    },
  }));
  return state;
});

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: (...args) => mocks.getSavedViews(...args),
  useCreateSavedView: () => ({ mutate: mocks.createSavedView }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("../DrawerToolbar", () => ({
  default: (props) => {
    mocks.toolbarProps(props);
    return null;
  },
}));

vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/components/imagine/ImagineChatPanel", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ImagineChatPanelStub() {
      return null;
    }),
  };
});

vi.mock("src/components/imagine/WidgetCanvas", () => ({
  default: ({ widgets, savedViewId }) => (
    <div data-testid="imagine-canvas" data-view={savedViewId ?? "unsaved"}>
      {widgets.map((w) => (
        <span key={w.id} data-testid="imagine-widget">
          {w.id}
        </span>
      ))}
    </div>
  ),
}));

import ImagineTab from "src/components/imagine/ImagineTab";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const renderDrawer = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />
    </QueryClientProvider>,
  );

const toolbar = () => mocks.toolbarProps.mock.lastCall[0];

const openTab = (tabId) =>
  act(() => {
    toolbar().onTabChange(tabId);
  });

const canvasWidgetIds = () =>
  screen.getAllByTestId("imagine-widget").map((el) => el.textContent);

describe("TraceDetailDrawerV2 saved Imagine views", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.toolbarProps.mockClear();
    mocks.createSavedView.mockReset();
    mocks.savedViews = mocks.initialSavedViews;
    // Reset once per test only: the store must carry over between tabs.
    useImagineStore.getState().reset();
  });

  it("shows only the selected view's widgets after passing through Trace", () => {
    renderDrawer();

    openTab("view-a");
    expect(canvasWidgetIds()).toEqual(["a-latency", "a-cost"]);

    openTab("trace");
    expect(screen.queryByTestId("imagine-canvas")).toBeNull();
    openTab("view-b");
    expect(canvasWidgetIds()).toEqual(["b-errors"]);

    openTab("trace");
    openTab("view-a");
    expect(canvasWidgetIds()).toEqual(["a-latency", "a-cost"]);
  });

  it("still loads the selected view when switching directly between views", () => {
    renderDrawer();

    openTab("view-b");
    expect(canvasWidgetIds()).toEqual(["b-errors"]);

    openTab("view-a");
    expect(canvasWidgetIds()).toEqual(["a-latency", "a-cost"]);

    openTab("view-b");
    expect(canvasWidgetIds()).toEqual(["b-errors"]);
  });

  it("opens the view an unsaved Imagine tab is saved as", () => {
    mocks.createSavedView.mockImplementation((payload, { onSuccess }) => {
      const view = {
        id: "view-c",
        name: payload.name,
        tab_type: "imagine",
        config: payload.config,
      };
      mocks.savedViews = {
        custom_views: [...mocks.savedViews.custom_views, view],
      };
      onSuccess({ data: { result: view } });
    });
    renderDrawer();
    act(() => {
      toolbar().onCreateImagineTab();
    });
    act(() => {
      useImagineStore
        .getState()
        .applyWidgetRender(
          { action: "add", widget: { id: "c-summary", type: "markdown" } },
          { projectId: "project-1", traceId: "trace-1", viewId: null },
        );
    });
    expect(screen.getByTestId("imagine-canvas")).toHaveAttribute(
      "data-view",
      "unsaved",
    );

    fireEvent.click(screen.getByRole("button", { name: "Save View" }));
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));

    expect(toolbar().activeTabId).toBe("view-c");
    expect(screen.getByTestId("imagine-canvas")).toHaveAttribute(
      "data-view",
      "view-c",
    );
    expect(canvasWidgetIds()).toEqual(["c-summary"]);
  });
});

describe("ImagineTab instances mounted on different saved views", () => {
  beforeEach(() => {
    useImagineStore.getState().reset();
  });

  it("keeps each drawer on its own view's widgets", () => {
    const [viewA, viewB] = mocks.initialSavedViews.custom_views;
    const drawerFor = (view) => (
      <div data-testid={`drawer-${view.id}`}>
        <ImagineTab
          traceId="trace-1"
          projectId="project-1"
          readOnly
          savedViewId={view.id}
          savedWidgets={view.config.widgets}
        />
      </div>
    );
    const widgetIdsIn = (view) =>
      within(screen.getByTestId(`drawer-${view.id}`))
        .getAllByTestId("imagine-widget")
        .map((el) => el.textContent);

    // A hidden drawer still holds its tab on view A...
    const { rerender } = render(<>{drawerFor(viewA)}</>);
    // ...when another drawer opens view B, which has fewer widgets.
    rerender(
      <>
        {drawerFor(viewA)}
        {drawerFor(viewB)}
      </>,
    );

    expect(widgetIdsIn(viewA)).toEqual(["a-latency", "a-cost"]);
    expect(widgetIdsIn(viewB)).toEqual(["b-errors"]);

    // Closing B uncovers A, which stayed mounted: it shows its own widgets.
    rerender(<>{drawerFor(viewA)}</>);
    expect(widgetIdsIn(viewA)).toEqual(["a-latency", "a-cost"]);
  });
});
