/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

// A traces list that fails to load says so and offers Retry, on the desktop
// grid and on the 390px card view, instead of an empty grid.

const { getMock, gridState } = vi.hoisted(() => ({
  getMock: vi.fn(),
  gridState: { api: null, props: null },
}));

vi.mock("ag-grid-react", async (importOriginal) => {
  const ReactModule = await import("react");
  const AgGridReact = ReactModule.forwardRef(
    function MockAgGridReact(props, ref) {
      gridState.props = props;
      ReactModule.useImperativeHandle(
        ref,
        () => ({
          get api() {
            return gridState.api;
          },
        }),
        [],
      );
      return <div data-testid="list-grid" style={props.containerStyle} />;
    },
  );
  return { ...(await importOriginal()), AgGridReact };
});
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", async (importOriginal) => ({
  ...(await importOriginal()),
  useAgThemeWith: () => ({}),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  readQuery: (...args) => getMock(...args),
}));
vi.mock("src/routes/hooks/use-url-state", async (importOriginal) => ({
  ...(await importOriginal()),
  useUrlState: () => ["day", vi.fn(), vi.fn()],
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));

import TraceGrid from "../TraceGrid";
import {
  QUERY_FAILED_RETRY_MESSAGE,
  QUERY_READ_RETRY_MESSAGE,
} from "src/utils/queryReadState";

const catchAllApi = (members) =>
  new Proxy(members, {
    get(target, key) {
      if (key in target) return target[key];
      if (typeof key === "symbol" || key === "then") return undefined;
      target[key] = vi.fn();
      return target[key];
    },
  });

const makeParams = () => ({
  request: { startRow: 0, endRow: 25, sortModel: [] },
  api: catchAllApi({
    getGui: vi.fn(() => ({
      querySelectorAll: vi.fn(() => [
        { getAttribute: vi.fn(() => "0"), textContent: "page-1" },
      ]),
    })),
    getRenderedNodes: vi.fn(() => []),
    paginationGetCurrentPage: vi.fn(() => 0),
  }),
  success: vi.fn(),
  fail: vi.fn(),
});

const baseProps = () => ({
  columns: [],
  filters: [{ column_id: "created_at" }],
  extraFilters: [],
  metricFilters: [],
  hasEvalFilter: false,
  cellHeight: "Short",
  compareType: "primary",
  projectId: "project-1",
  setColumns: vi.fn(),
  setExtraFilters: vi.fn(),
  setFilterOpen: vi.fn(),
  setFilters: vi.fn(),
  setLoading: vi.fn(),
});

const setViewport = (width) => {
  vi.stubGlobal("innerWidth", width);
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query) => {
      const max = /max-width:\s*([\d.]+)px/.exec(query);
      const min = /min-width:\s*([\d.]+)px/.exec(query);
      const matches =
        (!max || width <= Number(max[1])) && (!min || width >= Number(min[1]));
      return {
        matches,
        media: query,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };
    }),
  );
};

const renderFailedOverlay = async (props) => {
  render(<TraceGrid ref={React.createRef()} {...baseProps()} {...props} />);
  await waitFor(() => expect(gridState.props).not.toBeNull());
  const params = makeParams();
  gridState.api = params.api;
  await act(async () => {
    await gridState.props.serverSideDatasource.getRows(params);
  });
  // A failed first read settles with no rows, so AG Grid holds no failed
  // placeholder row that would hide this overlay.
  await waitFor(() => expect(params.success).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(gridState.props.loading).toBe(false));
  expect(params.success).toHaveBeenCalledWith({ rowData: [], rowCount: 0 });
  expect(params.fail).not.toHaveBeenCalled();
  const { container } = render(gridState.props.noRowsOverlayComponent());
  return { overlay: within(container), api: params.api };
};

const renderDegradedOverlay = async (props) => {
  getMock.mockReset();
  getMock.mockResolvedValue({
    data: {
      status: true,
      result: {
        config: [],
        table: [],
        metadata: {
          has_more: false,
          next_cursor: null,
          total_rows: 0,
          total_rows_is_lower_bound: false,
          query_complete: false,
          query_status: "degraded",
        },
      },
    },
  });
  const { container: gridContainer } = render(
    <TraceGrid ref={React.createRef()} {...baseProps()} {...props} />,
  );
  await waitFor(() => expect(gridState.props).not.toBeNull());
  const params = makeParams();
  gridState.api = params.api;
  await act(async () => {
    await gridState.props.serverSideDatasource.getRows(params);
  });
  await waitFor(() => expect(params.success).toHaveBeenCalled());
  await waitFor(() => expect(gridState.props.loading).toBe(false));
  const { container } = render(gridState.props.noRowsOverlayComponent());
  return {
    overlay: within(container),
    grid: within(gridContainer),
    api: params.api,
  };
};

describe.each([
  { name: "desktop grid", width: 1280 },
  { name: "390px cards", width: 390 },
])("traces list that fails to load, $name", ({ width }) => {
  beforeEach(() => {
    getMock.mockReset();
    getMock.mockRejectedValue(new Error("Request failed with status 500"));
    gridState.api = null;
    gridState.props = null;
    setViewport(width);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("says the traces could not be loaded instead of showing an empty list", async () => {
    const { overlay } = await renderFailedOverlay({
      rangeLabel: "Past 7D",
      onWidenRange: vi.fn(),
      onClearFilters: vi.fn(),
    });

    expect(overlay.getByText("Couldn't load traces")).toBeVisible();
    expect(overlay.getByText(QUERY_FAILED_RETRY_MESSAGE)).toBeVisible();
    expect(overlay.queryByText("No traces found")).not.toBeInTheDocument();
    expect(
      overlay.queryByText("No traces in this project yet"),
    ).not.toBeInTheDocument();
    expect(
      overlay.queryByRole("button", { name: "Show past 30 days" }),
    ).not.toBeInTheDocument();
    expect(
      overlay.queryByRole("link", { name: "Set up tracing" }),
    ).not.toBeInTheDocument();
  });

  it("re-runs the failed read from Retry", async () => {
    const { overlay, api } = await renderFailedOverlay({
      rangeLabel: "Past 7D",
    });

    const retry = overlay.getByRole("button", { name: "Retry" });
    expect(retry.parentElement.style.pointerEvents).toBe("auto");
    fireEvent.click(retry);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(api.refreshServerSide).toHaveBeenCalledWith({ purge: true });
    expect(api.retryServerSideLoads).not.toHaveBeenCalled();
  });

  it("offers Retry on a compare grid that has no range label", async () => {
    const { overlay, api } = await renderFailedOverlay({});

    expect(overlay.getByText("Couldn't load traces")).toBeVisible();
    fireEvent.click(overlay.getByRole("button", { name: "Retry" }));
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(api.refreshServerSide).toHaveBeenCalledWith({ purge: true });
    expect(api.retryServerSideLoads).not.toHaveBeenCalled();
  });

  it("shows the normal empty state once the retried read succeeds", async () => {
    const { overlay, api } = await renderFailedOverlay({
      rangeLabel: "Past 7D",
    });
    fireEvent.click(overlay.getByRole("button", { name: "Retry" }));
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(api.refreshServerSide).toHaveBeenCalledWith({ purge: true });
    expect(api.retryServerSideLoads).not.toHaveBeenCalled();

    getMock.mockReset();
    getMock.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          config: [],
          table: [],
          metadata: {
            has_more: false,
            next_cursor: null,
            total_rows: 0,
            total_rows_is_lower_bound: false,
          },
          query_complete: true,
          query_status: "complete",
        },
      },
    });
    const params = makeParams();
    gridState.api = params.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(params);
    });
    await waitFor(() => expect(params.success).toHaveBeenCalled());
    const { container } = render(gridState.props.noRowsOverlayComponent());
    const next = within(container);
    expect(next.getByText("No traces found")).toBeVisible();
    expect(next.queryByText("Couldn't load traces")).not.toBeInTheDocument();
  });

  it("re-reads the list from the first page when a degraded response left it empty", async () => {
    const { overlay, grid, api } = await renderDegradedOverlay({
      rangeLabel: "Past 7D",
    });

    expect(overlay.getByText("Couldn't load traces")).toBeVisible();
    expect(overlay.getByText(QUERY_READ_RETRY_MESSAGE)).toBeVisible();
    // Degraded empty page 0 is told only in the overlay, not repeated in the banner.
    expect(
      grid.queryByText(QUERY_READ_RETRY_MESSAGE),
    ).not.toBeInTheDocument();
    const retry = overlay.getByRole("button", { name: "Retry" });
    expect(retry.parentElement.style.pointerEvents).toBe("auto");
    fireEvent.click(retry);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(api.refreshServerSide).toHaveBeenCalledWith({ purge: true });
    expect(api.retryServerSideLoads).not.toHaveBeenCalled();
  });

  it("keeps the banner Retry when page 2 fails and page 3 loads", async () => {
    const makeNumberedPage = (prefix) => ({
      data: {
        status: true,
        result: {
          config: [],
          table: Array.from({ length: 25 }, (_, index) => ({
            trace_id: `${prefix}-${index}`,
            project_id: "project-1",
            trace_name: `${prefix} trace ${index}`,
          })),
          metadata: { total_rows: 75 },
          query_complete: true,
          query_status: "complete",
        },
      },
    });
    getMock.mockReset();
    getMock
      .mockResolvedValueOnce(makeNumberedPage("first"))
      .mockRejectedValueOnce(new Error("Request failed with status 500"))
      .mockResolvedValueOnce(makeNumberedPage("third"))
      .mockResolvedValueOnce(makeNumberedPage("second"));

    render(<TraceGrid ref={React.createRef()} {...baseProps()} />);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const pageParams = (startRow, endRow) => ({
      ...makeParams(),
      request: { startRow, endRow, sortModel: [] },
    });
    const findBanner = () =>
      screen
        .queryAllByRole("status")
        .find((node) => node.textContent.includes(QUERY_FAILED_RETRY_MESSAGE));

    const p1 = pageParams(0, 25);
    gridState.api = p1.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(p1);
    });
    expect(p1.success).toHaveBeenCalledTimes(1);

    // Page 2 fails: banner with Retry appears and overlay stays suppressed.
    const p2Failed = pageParams(25, 50);
    gridState.api = p2Failed.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(p2Failed);
    });
    expect(p2Failed.fail).toHaveBeenCalledTimes(1);
    expect(findBanner()).toBeDefined();
    expect(
      within(findBanner()).getByRole("button", { name: "Retry" }),
    ).toBeVisible();
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();

    // A different page (page 3) succeeds: page 2's banner Retry stays.
    const p3 = pageParams(50, 75);
    gridState.api = p3.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(p3);
    });
    expect(p3.success).toHaveBeenCalledTimes(1);
    expect(findBanner()).toBeDefined();
    expect(
      within(findBanner()).getByRole("button", { name: "Retry" }),
    ).toBeVisible();
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();

    // Clicking Retry resumes via retryServerSideLoads; once page 2 succeeds,
    // the banner clears.
    fireEvent.click(
      within(findBanner()).getByRole("button", { name: "Retry" }),
    );
    expect(p3.api.retryServerSideLoads).toHaveBeenCalledTimes(1);
    expect(p3.api.refreshServerSide).not.toHaveBeenCalled();

    const p2Retried = pageParams(25, 50);
    gridState.api = p2Retried.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(p2Retried);
    });
    expect(p2Retried.success).toHaveBeenCalledTimes(1);
    expect(findBanner()).toBeUndefined();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });

  it("re-runs a non-purging refresh from the banner Retry when a refresh fails", async () => {
    getMock.mockReset();
    getMock
      .mockResolvedValueOnce({
        data: {
          status: true,
          result: {
            config: [],
            table: [
              {
                trace_id: "trace-one",
                project_id: "project-1",
                trace_name: "checkout assistant",
              },
            ],
            metadata: {
              has_more: false,
              next_cursor: null,
              total_rows: 1,
              total_rows_is_lower_bound: false,
            },
            query_complete: true,
            query_status: "complete",
          },
        },
      })
      .mockRejectedValueOnce(new Error("Request failed with status 500"));

    render(<TraceGrid ref={React.createRef()} {...baseProps()} />);
    await waitFor(() => expect(gridState.props).not.toBeNull());

    const p1 = makeParams();
    gridState.api = p1.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(p1);
    });
    expect(p1.success).toHaveBeenCalledTimes(1);

    act(() => window.dispatchEvent(new Event("observe-refresh")));
    expect(p1.api.refreshServerSide).toHaveBeenCalledWith({ purge: false });
    p1.api.refreshServerSide.mockClear();

    const pRefresh = makeParams();
    gridState.api = pRefresh.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(pRefresh);
    });
    expect(pRefresh.fail).not.toHaveBeenCalled();
    expect(pRefresh.success).toHaveBeenCalledWith({
      rowData: p1.success.mock.calls[0][0].rowData,
      rowCount: 1,
    });
    expect(gridState.props.noRowsOverlayComponent()).toBeNull();

    const banner = screen
      .getAllByRole("status")
      .find((node) => node.textContent.includes(QUERY_FAILED_RETRY_MESSAGE));
    expect(banner).toBeDefined();
    fireEvent.click(within(banner).getByRole("button", { name: "Retry" }));
    expect(pRefresh.api.refreshServerSide).toHaveBeenCalledTimes(1);
    expect(pRefresh.api.refreshServerSide).toHaveBeenCalledWith({
      purge: false,
    });
    expect(pRefresh.api.retryServerSideLoads).not.toHaveBeenCalled();
  });
});
