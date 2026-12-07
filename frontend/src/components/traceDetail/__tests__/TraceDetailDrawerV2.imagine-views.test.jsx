import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "src/utils/test-utils";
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
  return {
    getSavedViews: vi.fn(() => ({ data: savedViews })),
    getTraceDetail: vi.fn(() => ({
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
    })),
    toolbarProps: vi.fn(),
  };
});

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: (...args) => mocks.getSavedViews(...args),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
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
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/components/imagine/WidgetCanvas", () => ({
  default: ({ widgets }) => (
    <div data-testid="imagine-canvas">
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

const originalReplaceAll = useImagineStore.getState().replaceAll;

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

const openTab = (tabId) =>
  act(() => {
    mocks.toolbarProps.mock.lastCall[0].onTabChange(tabId);
  });

const canvasWidgetIds = () =>
  screen.getAllByTestId("imagine-widget").map((el) => el.textContent);

describe("TraceDetailDrawerV2 saved Imagine views", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.toolbarProps.mockClear();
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
});

describe("ImagineTab instances mounted on different saved views", () => {
  beforeEach(() => {
    useImagineStore.getState().reset();
  });

  afterEach(() => {
    useImagineStore.setState({ replaceAll: originalReplaceAll });
  });

  it("does not reload a view another mounted tab has replaced", () => {
    const [viewA, viewB] = mocks.getSavedViews().data.custom_views;
    // Stop changing the store after a few calls so a regression fails here
    // instead of looping without end.
    const replaceAll = vi.fn((widgets) => {
      if (replaceAll.mock.calls.length <= 5) originalReplaceAll(widgets);
    });
    useImagineStore.setState({ replaceAll });

    const tabFor = (view) => (
      <ImagineTab
        key={view.id}
        traceId="trace-1"
        projectId="project-1"
        readOnly
        savedViewId={view.id}
        savedWidgets={view.config.widgets}
      />
    );

    // A hidden drawer still holds its tab on view A...
    const { rerender } = render(<>{tabFor(viewA)}</>);
    // ...when another drawer opens view B, which has fewer widgets.
    rerender(
      <>
        {tabFor(viewA)}
        {tabFor(viewB)}
      </>,
    );

    expect(replaceAll).toHaveBeenCalledTimes(2);
    const store = useImagineStore.getState();
    expect(store.widgets.map((w) => w.id)).toEqual(["b-errors"]);
    expect(store._savedViewId).toBe("view-b");
  });
});
