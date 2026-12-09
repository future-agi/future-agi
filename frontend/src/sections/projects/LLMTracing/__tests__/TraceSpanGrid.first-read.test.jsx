/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";

// A filter or search change replaces the grid datasource. The list read for
// the new query must start at once: the filter panel and the search box
// already wait for the user to stop typing, so a second fixed wait inside the
// grid only lengthens the skeleton.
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
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("../LLMTracingSpanDetailDrawer", () => ({ default: () => null }));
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
vi.mock("src/routes/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ observeId: "project-1" }),
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);

import SpanGrid from "../SpanGrid";
import TraceGrid, { TRACE_CARD_ROW_HEIGHT } from "../TraceGrid";
import { FAB_GUTTER_VAR } from "src/sections/common/ux/useFabGutter";
import { rulesOf as styleRulesOf } from "src/utils/__tests__/styleRules";

const listResponse = () => ({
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
    getGui: vi.fn(() => ({ querySelectorAll: vi.fn(() => []) })),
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
  setColumns: vi.fn(),
  setExtraFilters: vi.fn(),
  setFilterOpen: vi.fn(),
  setFilters: vi.fn(),
  setLoading: vi.fn(),
});

describe.each([{ kind: "trace" }, { kind: "span" }])(
  "$kind grid first page read",
  ({ kind }) => {
    beforeEach(() => {
      getMock.mockReset();
      gridState.api = null;
      gridState.props = null;
    });
    afterEach(() => vi.clearAllMocks());

    it("reads the first page once, and the grid adds no block-load wait", async () => {
      getMock.mockResolvedValue(listResponse());
      if (kind === "trace") {
        render(<TraceGrid {...baseProps()} projectId="project-1" />);
      } else {
        render(<SpanGrid {...baseProps()} />);
      }
      await waitFor(() => expect(gridState.props).not.toBeNull());

      // Positive control: the grid does read a page through its datasource.
      const params = makeParams();
      gridState.api = params.api;
      await act(async () => {
        await gridState.props.serverSideDatasource.getRows(params);
      });
      expect(getMock).toHaveBeenCalledTimes(1);
      expect(params.success).toHaveBeenCalledTimes(1);

      expect(gridState.props.blockLoadDebounceMillis ?? 0).toBe(0);
    });
  },
);

describe("trace list room for cards and its footer", () => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
  });
  afterEach(() => vi.unstubAllGlobals());

  it("fits seven whole phone cards before the row status and pager", async () => {
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query) => ({
        matches: query.includes("max-width"),
        addListener: vi.fn(),
        removeListener: vi.fn(),
      })),
    );
    const response = listResponse();
    response.data.result.table = Array.from({ length: 7 }, (_, i) => ({
      trace_id: `trace-${i}`,
      project_id: "project-1",
    }));
    response.data.result.metadata.total_rows = 7;
    getMock.mockResolvedValue(response);
    render(<TraceGrid {...baseProps()} projectId="project-1" />);
    // Phones open on cards; the scrollable table is one tap away.
    const cardsToggle = screen.getByRole("button", { name: "Trace cards" });
    expect(cardsToggle).toHaveAttribute("aria-pressed", "true");
    expect(gridState.props.rowHeight).toBe(TRACE_CARD_ROW_HEIGHT);
    fireEvent.click(cardsToggle);
    expect(cardsToggle).toHaveAttribute("aria-pressed", "false");
    expect(gridState.props.rowHeight).not.toBe(TRACE_CARD_ROW_HEIGHT);
    fireEvent.click(cardsToggle);
    expect(cardsToggle).toHaveAttribute("aria-pressed", "true");
    const params = makeParams();
    gridState.api = params.api;
    await act(async () => {
      await gridState.props.serverSideDatasource.getRows(params);
    });

    expect(gridState.props.rowHeight).toBe(TRACE_CARD_ROW_HEIGHT);
    expect(screen.getByTestId("pager-range")).toHaveTextContent("1–7 of 7");
    expect(screen.getByTestId("list-grid")).toHaveStyle({
      height: `${7 * TRACE_CARD_ROW_HEIGHT + 33}px`,
    });
    expect(gridState.props.headerHeight).toBe(0);
    expect(gridState.props.suppressHorizontalScroll).toBe(true);
    expect(
      gridState.props.isFullWidthRow({
        rowNode: { data: response.data.result.table[0] },
      }),
    ).toBe(true);
    expect(gridState.props.fullWidthCellRenderer).toBeTypeOf("function");
    expect(gridState.props.containerStyle.height).toBe(
      7 * TRACE_CARD_ROW_HEIGHT + 33,
    );
    expect(gridState.props.statusBar.statusPanels).toHaveLength(1);
  });

  it("keeps a phone card actionable without opening it when selected", () => {
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query) => ({
        matches: query.includes("max-width"),
        addListener: vi.fn(),
        removeListener: vi.fn(),
      })),
    );
    render(<TraceGrid {...baseProps()} projectId="project-1" />);
    const Card = gridState.props.fullWidthCellRenderer;
    const openTrace = vi.fn();
    const onSelectionChanged = vi.fn();
    const row = {
      trace_id: "trace-1",
      trace_name: "Support bot",
      project_id: "project-1",
      status: "Success",
      latency: 820,
      cost: "0.00006",
      start_time: "2026-11-28T15:14:47.000Z",
      prompt_tokens: 82,
      completion_tokens: 80,
      total_tokens: 162,
    };
    let selected = false;
    const node = {
      isSelected: () => selected,
      setSelected: vi.fn((next) => {
        selected = next;
      }),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    render(
      <Card
        data={row}
        node={node}
        context={{ canBookmark: false }}
        api={{}}
        openTrace={openTrace}
        onSelectionChanged={onSelectionChanged}
      />,
    );

    expect(screen.getByText("162 total")).toBeInTheDocument();
    expect(screen.getByText("820ms")).toBeInTheDocument();
    expect(screen.getByText("$0.00006")).toBeInTheDocument();
    // The card shows how long ago; the full time is in its tooltip.
    expect(screen.getByText(/ ago$/, { selector: "time" })).toHaveAttribute(
      "datetime",
      row.start_time,
    );
    expect(
      screen.getByRole("button", { name: "Bookmark trace" }),
    ).toBeDisabled();
    const checkbox = screen.getByRole("checkbox", {
      name: "Select trace Support bot",
    });
    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    expect(node.setSelected).toHaveBeenCalledWith(true);
    expect(onSelectionChanged).toHaveBeenCalledOnce();
    expect(openTrace).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Support bot" }));
    expect(openTrace).toHaveBeenCalledWith(row);
  });

  it("fits the desktop grid and Next above the dashboard launcher gutter", () => {
    render(<TraceGrid {...baseProps()} projectId="project-1" />);
    const box = screen.getByTestId("list-grid").parentElement;
    const rulesOf = (element) =>
      [...document.styleSheets]
        .flatMap((sheet) => [...sheet.cssRules])
        .filter((rule) =>
          [...element.classList].some(
            (name) => rule.selectorText === `.${name}`,
          ),
        );
    const rule = rulesOf(box).find((rule) => rule.style?.height);
    const next = screen.getByRole("button", { name: "Next page" });
    expect(next).toBeVisible();
    // The pager reserves the launcher gutter once; the grid box does not
    // take it off again.
    expect(rule.style.height).not.toContain(FAB_GUTTER_VAR);
    let pager = next.parentElement;
    while (
      pager &&
      !styleRulesOf(pager).base?.["padding-bottom"]?.includes(FAB_GUTTER_VAR)
    ) {
      pager = pager.parentElement;
    }
    expect(pager).not.toBeNull();
    expect(pager).toContainElement(next);
  });
});
