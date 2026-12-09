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
// when the first read fails, the grid says "Couldn't load traces" and offers
// Retry, instead of AG Grid's failed "ERR" placeholder rows under the generic
// read banner. Retry reads the list again and shows the rows it returns.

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
import {
  QUERY_FAILED_RETRY_MESSAGE,
  QUERY_READ_RETRY_MESSAGE,
} from "src/utils/queryReadState";

const SSRM_WAIT = { timeout: 5000 };

const ROWS = [
  {
    trace_id: "trace-one",
    project_id: "project-1",
    trace_name: "checkout assistant",
    status: "OK",
    latency: 1234,
    start_time: "2026-11-30T06:00:00.000Z",
  },
  {
    trace_id: "trace-two",
    project_id: "project-1",
    trace_name: "refund agent",
    status: "ERROR",
    latency: 87,
    start_time: "2026-11-30T05:00:00.000Z",
  },
];

const REFRESHED_ROWS = [
  {
    trace_id: "trace-three",
    project_id: "project-1",
    trace_name: "onboarding assistant",
    status: "OK",
    latency: 210,
    start_time: "2026-11-30T07:00:00.000Z",
  },
];

const listResponse = (table) => ({
  data: {
    status: true,
    result: {
      config: [],
      table,
      metadata: {
        has_more: false,
        next_cursor: null,
        total_rows: table.length,
        total_rows_is_lower_bound: false,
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
  "traces list on the real grid whose first read fails, $name",
  ({ width }) => {
    beforeEach(() => {
      getMock.mockReset();
      getMock.mockRejectedValueOnce(
        new Error("Request failed with status 500"),
      );
      setViewport(width);
    });
    afterEach(() => {
      vi.unstubAllGlobals();
    });

    it("shows Couldn't load traces with Retry, not ERR rows or the generic banner", async () => {
      const { container } = render(
        <TraceGrid ref={React.createRef()} {...baseProps()} />,
      );

      expect(
        await screen.findByText("Couldn't load traces", undefined, SSRM_WAIT),
      ).toBeVisible();
      expect(screen.getByText(QUERY_FAILED_RETRY_MESSAGE)).toBeVisible();
      // The failure is said once, inside the grid's own state, not again in a
      // banner above it.
      expect(screen.getAllByText(QUERY_FAILED_RETRY_MESSAGE)).toHaveLength(1);
      expect(container.querySelector(".ag-overlay")).toContainElement(
        screen.getByText("Couldn't load traces"),
      );
      expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
      expect(screen.queryByText("ERR")).not.toBeInTheDocument();
      expect(container.querySelectorAll(".ag-row")).toHaveLength(0);
      expect(screen.queryByText("No traces found")).not.toBeInTheDocument();
      expect(getMock).toHaveBeenCalledTimes(1);
    });

    it("reads the list again from Retry and shows the rows it returns", async () => {
      const { container } = render(
        <TraceGrid ref={React.createRef()} {...baseProps()} />,
      );
      const retry = await screen.findByRole(
        "button",
        { name: "Retry" },
        SSRM_WAIT,
      );
      getMock.mockResolvedValueOnce(listResponse(ROWS));

      await act(async () => {
        fireEvent.click(retry);
      });

      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2), SSRM_WAIT);
      expect(getMock.mock.calls[1][1].params).toEqual(
        expect.objectContaining({ cursor_mode: true, page_number: 0 }),
      );
      expect(getMock.mock.calls[1][1].params).not.toHaveProperty("cursor");
      expect(
        (await screen.findAllByText("refund agent", undefined, SSRM_WAIT))
          .length,
      ).toBeGreaterThan(0);
      expect(screen.getAllByText("checkout assistant").length).toBeGreaterThan(
        0,
      );
      expect(
        screen.queryByText("Couldn't load traces"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText(QUERY_FAILED_RETRY_MESSAGE),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("ERR")).not.toBeInTheDocument();
      expect(container.querySelector(".ag-overlay")).not.toHaveTextContent(
        "Couldn't load traces",
      );
    });

    it("keeps shown rows and offers banner Retry when a refresh fails", async () => {
      getMock.mockReset();
      getMock
        .mockResolvedValueOnce(listResponse(ROWS))
        .mockRejectedValueOnce(new Error("Request failed with status 500"));

      render(<TraceGrid ref={React.createRef()} {...baseProps()} />);

      expect(
        (await screen.findAllByText("checkout assistant", undefined, SSRM_WAIT))
          .length,
      ).toBeGreaterThan(0);
      expect(screen.getAllByText("refund agent").length).toBeGreaterThan(0);

      await act(async () => {
        window.dispatchEvent(new Event("observe-refresh"));
      });

      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2), SSRM_WAIT);
      await screen.findAllByText(
        QUERY_FAILED_RETRY_MESSAGE,
        undefined,
        SSRM_WAIT,
      );
      const banner = screen
        .getAllByRole("status")
        .find((node) => node.textContent.includes(QUERY_FAILED_RETRY_MESSAGE));
      expect(banner).toBeDefined();
      expect(
        within(banner).getByText(QUERY_FAILED_RETRY_MESSAGE),
      ).toBeVisible();
      expect(
        within(banner).getByRole("button", { name: "Retry" }),
      ).toBeVisible();
      // Rows already on screen stay visible; the failure is told once in the
      // banner with a single Retry and no "Couldn't load traces" overlay.
      expect(screen.getAllByText("checkout assistant").length).toBeGreaterThan(
        0,
      );
      expect(screen.getAllByText("refund agent").length).toBeGreaterThan(0);
      expect(screen.getAllByText(QUERY_FAILED_RETRY_MESSAGE)).toHaveLength(1);
      expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
      expect(
        screen.queryByText("Couldn't load traces"),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("ERR")).not.toBeInTheDocument();

      getMock.mockResolvedValueOnce(listResponse(REFRESHED_ROWS));
      await act(async () => {
        fireEvent.click(within(banner).getByRole("button", { name: "Retry" }));
      });

      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(3), SSRM_WAIT);
      expect(
        (
          await screen.findAllByText(
            "onboarding assistant",
            undefined,
            SSRM_WAIT,
          )
        ).length,
      ).toBeGreaterThan(0);
      await waitFor(
        () =>
          expect(
            screen.queryByText(QUERY_FAILED_RETRY_MESSAGE),
          ).not.toBeInTheDocument(),
        SSRM_WAIT,
      );
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText("Couldn't load traces"),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("ERR")).not.toBeInTheDocument();
    });

    it("shows a degraded empty first page once in the overlay without a banner", async () => {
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
              query_complete: false,
              query_status: "degraded",
            },
          },
        },
      });

      const { container } = render(
        <TraceGrid ref={React.createRef()} {...baseProps()} />,
      );

      expect(
        await screen.findByText("Couldn't load traces", undefined, SSRM_WAIT),
      ).toBeVisible();
      expect(screen.getAllByText(QUERY_READ_RETRY_MESSAGE)).toHaveLength(1);
      expect(container.querySelector(".ag-overlay")).toContainElement(
        screen.getByText(QUERY_READ_RETRY_MESSAGE),
      );
      expect(
        screen
          .queryAllByRole("status")
          .some((node) => node.textContent.includes(QUERY_READ_RETRY_MESSAGE)),
      ).toBe(false);
      expect(screen.getAllByRole("button", { name: "Retry" })).toHaveLength(1);
    });

    it("shows No traces found after a failed first read refreshes with no rows", async () => {
      render(<TraceGrid ref={React.createRef()} {...baseProps()} />);

      expect(
        await screen.findByText("Couldn't load traces", undefined, SSRM_WAIT),
      ).toBeVisible();
      getMock.mockResolvedValueOnce(listResponse([]));

      await act(async () => {
        window.dispatchEvent(new Event("observe-refresh"));
      });

      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2), SSRM_WAIT);
      expect(
        await screen.findByText("No traces found", undefined, SSRM_WAIT),
      ).toBeVisible();
      expect(
        screen.queryByText("Couldn't load traces"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText(QUERY_FAILED_RETRY_MESSAGE),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Retry" }),
      ).not.toBeInTheDocument();
    });
  },
);
