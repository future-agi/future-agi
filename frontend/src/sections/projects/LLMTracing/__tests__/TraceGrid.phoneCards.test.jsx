/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, render, screen, within } from "src/utils/test-utils";

// Observe traces on a phone (below the theme's sm breakpoint, 640px): the
// list opens as cards, so every trace shows its Status without scrolling
// sideways. From sm up the table is unchanged.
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
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);

import TraceGrid, { TRACE_CARD_ROW_HEIGHT } from "../TraceGrid";
import { useLLMTracingStore } from "../states";

const MINUTE = 60 * 1000;
const ROWS = [
  {
    trace_id: "trace-ok",
    project_id: "project-1",
    trace_name:
      "checkout assistant answers a long question about the order history",
    status: "OK",
    latency: 1234,
    start_time: new Date(Date.now() - 5 * MINUTE).toISOString(),
  },
  {
    trace_id: "trace-error",
    project_id: "project-1",
    trace_name: "refund agent",
    status: "ERROR",
    latency: 87,
    start_time: new Date(Date.now() - 3 * 60 * MINUTE).toISOString(),
  },
];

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
  // The theme's sm breakpoint is 640px: down("sm") is max-width 639.95px.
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

const makeNode = (data) => {
  let selected = false;
  return {
    data,
    id: data.trace_id,
    isSelected: vi.fn(() => selected),
    setSelected: vi.fn((next) => {
      selected = next;
    }),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  };
};

// Render what AG Grid would paint for one full-width row.
const renderCard = (data) => {
  const { fullWidthCellRenderer: Card, fullWidthCellRendererParams } =
    gridState.props;
  const node = makeNode(data);
  const api = { getServerSideSelectionState: vi.fn(() => ({})) };
  const view = render(
    <div style={{ width: `${window.innerWidth}px` }}>
      <Card
        {...fullWidthCellRendererParams}
        data={data}
        node={node}
        api={api}
        context={gridState.props.context}
      />
    </div>,
  );
  return { ...view, node };
};

describe.each([390, 360])("Observe traces list at %ipx", (width) => {
  beforeEach(() => {
    getMock.mockReset();
    gridState.api = null;
    gridState.props = null;
    setViewport(width);
    act(() => useLLMTracingStore.setState({ traceDetailDrawerOpen: null }));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("opens as cards, not as squeezed table columns", () => {
    render(<TraceGrid {...baseProps()} />);
    expect(gridState.props.rowHeight).toBe(TRACE_CARD_ROW_HEIGHT);
    expect(gridState.props.headerHeight).toBe(0);
    expect(gridState.props.suppressHorizontalScroll).toBe(true);
    for (const data of ROWS) {
      expect(gridState.props.isFullWidthRow({ rowNode: { data } })).toBe(true);
    }
    expect(screen.getByRole("button", { name: "Trace cards" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("keeps the empty pinned name column from covering the cards", () => {
    render(<TraceGrid {...baseProps()} />);
    const host = screen.getByTestId("list-grid").parentElement;
    const pinned = document.createElement("div");
    pinned.className = "ag-pinned-left-cols-container";
    host.appendChild(pinned);
    expect(getComputedStyle(pinned).visibility).toBe("hidden");
    expect(getComputedStyle(pinned).pointerEvents).toBe("none");
  });

  it.each(ROWS.map((row) => [row.status, row]))(
    "shows the %s Status as coloured text on every card",
    (label, data) => {
      render(<TraceGrid {...baseProps()} />);
      const { getByTestId } = renderCard(data);
      const status = getByTestId("trace-card-status");
      expect(status).toBeVisible();
      expect(status).toHaveTextContent(label);
      // The status never gives its room to a long name.
      expect(getComputedStyle(status).flexShrink).toBe("0");
      expect(getComputedStyle(status).whiteSpace).toBe("nowrap");
      const dot = status.querySelector('[aria-hidden="true"]');
      expect(dot).not.toBeNull();
    },
  );

  it("keeps every card inside the screen width", () => {
    render(<TraceGrid {...baseProps()} />);
    const { getByTestId } = renderCard(ROWS[0]);
    const card = getByTestId("trace-card");
    const style = getComputedStyle(card);
    expect(style.overflow).toBe("hidden");
    expect(style.minWidth).toBe("0");
    expect(style.maxWidth).toBe("100%");
    // No part of a card asks for a fixed width wider than the screen.
    for (const element of card.querySelectorAll("*")) {
      const fixed = parseFloat(getComputedStyle(element).width);
      if (!Number.isNaN(fixed)) expect(fixed).toBeLessThanOrEqual(width);
      const min = parseFloat(getComputedStyle(element).minWidth);
      if (!Number.isNaN(min)) expect(min).toBeLessThanOrEqual(width);
    }
    // A long name wraps onto two lines instead of pushing the card wider.
    const name = within(card)
      .getByRole("button", { name: ROWS[0].trace_name })
      .querySelector("span");
    expect(getComputedStyle(name).overflowWrap).toBe("anywhere");
    expect(getComputedStyle(name).whiteSpace).toBe("normal");
    expect(getComputedStyle(name).webkitLineClamp ?? "2").toBe("2");
  });

  it("shows latency and the relative time, with the full time on hover", async () => {
    const user = userEvent.setup();
    render(<TraceGrid {...baseProps()} />);
    const { getByTestId } = renderCard(ROWS[1]);
    const card = getByTestId("trace-card");
    expect(within(card).getByText("87ms")).toBeInTheDocument();
    const time = within(card).getByText("about 3 hours ago");
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("dateTime", ROWS[1].start_time);
    expect(time).toHaveAttribute("tabindex", "0");
    await user.hover(time);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip.textContent).toMatch(/\d{1,2}:\d{2}/);
    expect(tooltip.textContent).not.toMatch(/ago/);
  });

  it("opens the trace drawer with Enter on the card and with a tap", async () => {
    const user = userEvent.setup();
    render(<TraceGrid {...baseProps()} />);
    const { getByTestId } = renderCard(ROWS[1]);
    const card = getByTestId("trace-card");
    const open = within(card).getByRole("button", { name: "refund agent" });
    open.focus();
    await user.keyboard("{Enter}");
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toMatchObject({
      traceId: "trace-error",
      projectId: "project-1",
    });

    act(() => useLLMTracingStore.setState({ traceDetailDrawerOpen: null }));
    await user.click(getByTestId("trace-card-status"));
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toMatchObject({
      traceId: "trace-error",
    });
  });

  it("selects the trace from the card checkbox without opening it", async () => {
    const user = userEvent.setup();
    render(<TraceGrid {...baseProps()} />);
    const { node } = renderCard(ROWS[0]);
    await user.click(
      screen.getByRole("checkbox", {
        name: `Select trace ${ROWS[0].trace_name}`,
      }),
    );
    expect(node.setSelected).toHaveBeenCalledWith(true);
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toBeNull();
  });
});

describe("Observe traces list at 1440px", () => {
  beforeEach(() => {
    gridState.props = null;
    setViewport(1440);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("keeps the table", () => {
    render(<TraceGrid {...baseProps()} />);
    const pinned = document.createElement("div");
    pinned.className = "ag-pinned-left-cols-container";
    screen.getByTestId("list-grid").parentElement.appendChild(pinned);
    expect(getComputedStyle(pinned).visibility).not.toBe("hidden");
    expect(gridState.props.rowHeight).not.toBe(TRACE_CARD_ROW_HEIGHT);
    expect(gridState.props.headerHeight).toBe(32);
    expect(gridState.props.isFullWidthRow).toBeUndefined();
    expect(gridState.props.suppressHorizontalScroll).toBeFalsy();
    expect(
      screen.queryByRole("button", { name: "Trace cards" }),
    ).not.toBeInTheDocument();
  });
});
