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

// The traces list on the real AG Grid server-side row model (no grid mock):
// page 1 loads, then the read for page 2 fails. The banner above the grid says
// so with a Retry button (not the first-read "Couldn't load traces" overlay),
// and Retry reads page 2 again and shows its rows.

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));

vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", async (importOriginal) => ({
  ...(await importOriginal()),
  useAgThemeWith: () => undefined,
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
import { OBSERVE_LIST_DEFAULT_PAGE_SIZE } from "src/config/runtime_limits";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";

const SSRM_WAIT = { timeout: 5000 };

const makeRows = (prefix) =>
  Array.from({ length: OBSERVE_LIST_DEFAULT_PAGE_SIZE }, (_, index) => ({
    trace_id: `${prefix}-${index}`,
    project_id: "project-1",
    trace_name: `${prefix} trace ${index}`,
    status: "OK",
    latency: 100 + index,
    start_time: "2026-11-30T06:00:00.000Z",
  }));
const PAGE_ONE = makeRows("first");
const PAGE_TWO = makeRows("second");

const listResponse = (table, { hasMore, nextCursor }) => ({
  data: {
    status: true,
    result: {
      config: [],
      table,
      metadata: {
        has_more: hasMore,
        next_cursor: nextCursor,
        total_rows: table.length,
        total_rows_is_lower_bound: hasMore,
      },
      query_complete: true,
      query_status: "complete",
    },
  },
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
  rangeLabel: "Past 7D",
  onWidenRange: vi.fn(),
  onClearFilters: vi.fn(),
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

describe.each([
  { name: "desktop grid", width: 1440 },
  { name: "390px cards", width: 390 },
])(
  "traces list on the real grid whose later page read fails, $name",
  ({ width }) => {
    beforeEach(() => {
      getMock.mockReset();
      getMock.mockResolvedValueOnce(
        listResponse(PAGE_ONE, { hasMore: true, nextCursor: "cursor-page-2" }),
      );
      getMock.mockRejectedValueOnce(
        new Error("Request failed with status 500"),
      );
      setViewport(width);
    });
    afterEach(() => {
      vi.unstubAllGlobals();
    });

    // The grid footer also has a role=status ("Viewing: n rows"); the banner is
    // the one carrying the read-failure message.
    const findBanner = async () => {
      await screen.findAllByText(
        QUERY_FAILED_RETRY_MESSAGE,
        undefined,
        SSRM_WAIT,
      );
      return screen
        .getAllByRole("status")
        .find((node) => node.textContent.includes(QUERY_FAILED_RETRY_MESSAGE));
    };

    const openFailedSecondPage = async () => {
      const view = render(
        <TraceGrid ref={React.createRef()} {...baseProps()} />,
      );
      expect(
        (await screen.findAllByText("first trace 0", undefined, SSRM_WAIT))
          .length,
      ).toBeGreaterThan(0);
      const next = await screen.findByRole(
        "button",
        { name: "Next page" },
        SSRM_WAIT,
      );
      await waitFor(() => expect(next).toBeEnabled(), SSRM_WAIT);
      await act(async () => {
        fireEvent.click(next);
      });
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2), SSRM_WAIT);
      return view;
    };

    it("shows the banner with Retry over a failed block of ERR rows", async () => {
      const { container } = await openFailedSecondPage();

      const banner = await findBanner();
      expect(banner).toHaveTextContent(QUERY_FAILED_RETRY_MESSAGE);
      expect(
        within(banner).getByText(QUERY_FAILED_RETRY_MESSAGE),
      ).toBeVisible();
      expect(
        within(banner).getByRole("button", { name: "Retry" }),
      ).toBeVisible();
      expect(getMock).toHaveBeenCalledTimes(2);
      // Page 2 has no rows yet; page 1's rows are not shown as page 2.
      expect(screen.queryByText("second trace 0")).not.toBeInTheDocument();
      expect(screen.queryByText("first trace 0")).not.toBeInTheDocument();
      // AG Grid's failed block for page 2 paints one row of "ERR" cells, so
      // the grid is not blank ...
      expect(screen.getAllByText("ERR").length).toBeGreaterThan(0);
      expect(
        container.querySelectorAll(".ag-center-cols-container .ag-row"),
      ).toHaveLength(1);
      // ... and the failure is told once: no "Couldn't load traces" overlay
      // and a single Retry, the banner's.
      expect(
        screen.queryByText("Couldn't load traces"),
      ).not.toBeInTheDocument();
      expect(screen.getAllByText(QUERY_FAILED_RETRY_MESSAGE)).toHaveLength(1);
      expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
    });

    it("reads page 2 again from the banner Retry and shows its rows", async () => {
      await openFailedSecondPage();
      const banner = await findBanner();
      const retry = within(banner).getByRole("button", { name: "Retry" });
      getMock.mockResolvedValueOnce(
        listResponse(PAGE_TWO, { hasMore: false, nextCursor: null }),
      );

      await act(async () => {
        fireEvent.click(retry);
      });

      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(3), SSRM_WAIT);
      expect(getMock.mock.calls[2][1].params).toEqual(
        expect.objectContaining({
          cursor_mode: true,
          cursor: "cursor-page-2",
        }),
      );
      expect(
        (await screen.findAllByText("second trace 0", undefined, SSRM_WAIT))
          .length,
      ).toBeGreaterThan(0);
      // The banner (and its Retry) clears once the retried page loaded.
      await waitFor(
        () =>
          expect(
            screen
              .queryAllByRole("status")
              .some((node) =>
                node.textContent.includes(QUERY_FAILED_RETRY_MESSAGE),
              ),
          ).toBe(false),
        SSRM_WAIT,
      );
      expect(screen.queryByText("ERR")).not.toBeInTheDocument();
      expect(
        screen.queryByText("Couldn't load traces"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();
    });
  },
);
