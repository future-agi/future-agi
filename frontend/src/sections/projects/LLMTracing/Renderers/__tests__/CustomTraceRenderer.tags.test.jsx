import React from "react";
import { afterEach, describe, it, expect, vi } from "vitest";
import { act, render, screen, userEvent } from "src/utils/test-utils";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import { AG_GRID_MODE_OVERRIDE } from "src/utils/ag-grid-license";
import { OBSERVE_LIST_REFRESH_EVENT } from "../../../observeEvents";
import BookmarkCell from "../BookmarkCell";
import CustomTraceRenderer from "../CustomTraceRenderer";

// The tags the server answers the next save with.
const popover = vi.hoisted(() => ({ stored: [] }));

// Stub the real popover (react-query / network) so these tests focus on the
// renderer's wiring: which entity it targets, and that a save shows in the
// server-side grid (which the cache invalidation can't do).
vi.mock("src/components/traceDetail/AddTagsPopover", () => ({
  default: ({ open, traceId, spanId, onClose, onSuccess }) => (
    <div
      data-testid="add-tags-popover"
      data-open={String(open)}
      data-trace-id={traceId ?? ""}
      data-span-id={spanId ?? ""}
    >
      {open && (
        <>
          <button
            type="button"
            data-testid="popover-saved"
            onClick={() => onSuccess?.(popover.stored)}
          >
            save
          </button>
          <button
            type="button"
            data-testid="popover-close"
            onClick={() => onClose?.()}
          >
            close
          </button>
        </>
      )}
    </div>
  ),
}));
vi.mock("src/api/project/trace-bookmark", () => ({
  TRACE_BOOKMARK_ERROR: "error",
  setTraceBookmark: ({ bookmarked }) => Promise.resolve(bookmarked),
}));

const renderTagsColumn = (overrides = {}) => {
  const refreshServerSide = vi.fn();
  const params = {
    // The grid identifies a column via colDef.context.sourceColumn; the
    // grid-level context carries entityType.
    colDef: { context: { sourceColumn: { id: "tags" } } },
    value: ["production"],
    data: { trace_id: "trace-1", span_id: "span-root" },
    api: { refreshServerSide },
    context: { entityType: "trace" },
    ...overrides,
  };
  const utils = render(<CustomTraceRenderer {...params} />);
  return { ...utils, refreshServerSide };
};

describe("CustomTraceRenderer — tags column", () => {
  it("targets the trace on the trace grid even when the row carries a root span_id", async () => {
    const user = userEvent.setup();
    const { container } = renderTagsColumn();

    await user.click(container.firstChild);

    const popoverElement = screen.getByTestId("add-tags-popover");
    expect(popoverElement).toHaveAttribute("data-trace-id", "trace-1");
    expect(popoverElement).toHaveAttribute("data-span-id", "");
  });

  it("targets the span when the grid context is 'span'", async () => {
    const user = userEvent.setup();
    const { container } = renderTagsColumn({
      value: ["latency"],
      data: { trace_id: "trace-1", span_id: "span-9" },
      context: { entityType: "span" },
    });

    await user.click(container.firstChild);

    const popoverElement = screen.getByTestId("add-tags-popover");
    expect(popoverElement).toHaveAttribute("data-span-id", "span-9");
    expect(popoverElement).toHaveAttribute("data-trace-id", "");
  });

  // The trace and span grids keep the pages they have read. Reading the list
  // again would put the reader back on page 1, so the row is changed instead.
  it.each(["trace", "span"])(
    "shows the stored tags on the %s row without reading the list again",
    async (entityType) => {
      const user = userEvent.setup();
      const refreshed = vi.fn();
      window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, refreshed);
      try {
        const row = { trace_id: "trace-1", span_id: "span-1", tags: ["old"] };
        const node = { data: row, setData: vi.fn() };
        const { container, refreshServerSide } = renderTagsColumn({
          context: { entityType },
          node,
        });

        // Opened and closed without a change.
        await user.click(container.firstChild);
        await user.click(screen.getByTestId("popover-close"));
        expect(node.setData).not.toHaveBeenCalled();

        popover.stored = ["old", "stored"];
        await user.click(container.firstChild);
        await user.click(screen.getByTestId("popover-saved"));
        expect(node.setData).not.toHaveBeenCalled();

        await user.click(screen.getByTestId("popover-close"));
        expect(node.setData).toHaveBeenCalledTimes(1);
        // The same object: the page the grid keeps holds it too.
        expect(node.setData.mock.calls[0][0]).toBe(row);
        expect(row.tags).toEqual(["old", "stored"]);
        expect(refreshed).not.toHaveBeenCalled();
        expect(refreshServerSide).not.toHaveBeenCalled();
      } finally {
        window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, refreshed);
      }
    },
  );

  it("refreshes any other server-side grid through its own api after a save", async () => {
    const user = userEvent.setup();
    const { container, refreshServerSide } = renderTagsColumn({ context: {} });

    await user.click(container.firstChild);
    await user.click(screen.getByTestId("popover-close"));
    expect(refreshServerSide).not.toHaveBeenCalled();

    await user.click(container.firstChild);
    await user.click(screen.getByTestId("popover-saved"));
    await user.click(screen.getByTestId("popover-close"));
    expect(refreshServerSide).toHaveBeenCalledTimes(1);
  });
});

// With a licence key the lists run on AG Grid Enterprise, without one on the
// Community infinite row model.
describe.each(["enterprise", "community"])(
  "tags saved on page 3 of a real %s grid",
  (gridMode) => {
    const previousMode = globalThis[AG_GRID_MODE_OVERRIDE];
    afterEach(() => {
      globalThis[AG_GRID_MODE_OVERRIDE] = previousMode;
    });

    it("keeps the reader on the page, and the tags after paging away and back", async () => {
      globalThis[AG_GRID_MODE_OVERRIDE] = gridMode;
      const user = userEvent.setup();
      // The list answers a page it has read before from these same objects.
      const rows = Array.from({ length: 8 }, (_, index) => ({
        trace_id: `trace-${index + 1}`,
        project_id: "project-1",
        bookmarked: false,
        tags: [`old-${index + 1}`],
      }));
      const getRows = vi.fn(({ request, success }) =>
        success({
          rowData: rows.slice(request.startRow, request.endRow),
          rowCount: rows.length,
        }),
      );
      const gridRef = React.createRef();
      const gridProps = {
        columnDefs: [
          { colId: "bookmark", cellRenderer: BookmarkCell },
          {
            field: "tags",
            cellRenderer: CustomTraceRenderer,
            context: { sourceColumn: { id: "tags" } },
          },
        ],
        context: { entityType: "trace" },
        getRowId: ({ data }) => data.trace_id,
        serverSideDatasource: { getRows },
      };
      render(
        <AgGridReact
          ref={gridRef}
          theme="legacy"
          domLayout="autoHeight"
          suppressColumnVirtualisation
          rowModelType="serverSide"
          pagination
          paginationPageSize={1}
          paginationPageSizeSelector={false}
          cacheBlockSize={1}
          maxBlocksInCache={1}
          {...gridProps}
        />,
      );
      await screen.findByText("old-1");
      const goToPage = async (page, text) => {
        act(() => gridRef.current.api.paginationGoToPage(page));
        await screen.findByText(text);
      };
      const openTags = () =>
        user.click(screen.getByRole("button", { name: "Edit tags" }));
      const saveTags = async (stored) => {
        popover.stored = stored;
        await openTags();
        await user.click(screen.getByTestId("popover-saved"));
        await user.click(screen.getByTestId("popover-close"));
        await screen.findByText(stored[0]);
      };
      const currentPage = () => gridRef.current.api.paginationGetCurrentPage();

      await goToPage(2, "old-3");
      const reads = getRows.mock.calls.length;
      await openTags();
      await user.click(screen.getByTestId("popover-close"));
      expect(screen.getByText("old-3")).toBeInTheDocument();

      await saveTags(["first"]);
      await user.click(screen.getByRole("button", { name: "Bookmark trace" }));
      await screen.findByRole("button", { name: "Remove bookmark" });
      await saveTags(["second"]);
      expect(screen.queryByText("first")).not.toBeInTheDocument();
      expect(currentPage()).toBe(2);
      expect(getRows).toHaveBeenCalledTimes(reads);

      await goToPage(6, "old-7");
      await goToPage(2, "second");
      expect(getRows.mock.calls.length).toBeGreaterThan(reads + 1);
      expect(
        screen.getByRole("button", { name: "Remove bookmark" }),
      ).toBeInTheDocument();
    });
  },
);
