import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import DataTablePagination from "src/components/data-table/DataTablePagination";
import CursorGridPagination from "../CursorGridPagination";

// The Observe projects list pages with the shared DataTablePagination footer;
// traces, spans and sessions page with CursorGridPagination. Both must name
// the page-size picker the same way.
describe("Observe pager page-size label", () => {
  it("names the page-size picker the same on the projects list and on traces", () => {
    render(
      <>
        <div data-testid="projects-pager">
          <DataTablePagination
            page={0}
            pageSize={25}
            total={60}
            onPageChange={vi.fn()}
            onPageSizeChange={vi.fn()}
          />
        </div>
        <div data-testid="traces-pager">
          <CursorGridPagination
            page={1}
            pageSize={25}
            hasMore
            provenNext
            onPageChange={vi.fn()}
            onPageSizeChange={vi.fn()}
          />
        </div>
      </>,
    );

    const projects = within(screen.getByTestId("projects-pager"));
    const traces = within(screen.getByTestId("traces-pager"));

    expect(projects.getByLabelText("Rows per page")).toBeInTheDocument();
    expect(traces.getByLabelText("Rows per page")).toBeInTheDocument();
    // The words users read must match too, colon included.
    expect(projects.getByText(/^Rows per page:/)).toBeInTheDocument();
    expect(traces.getByText("Rows per page:")).toBeInTheDocument();
    expect(traces.queryByText(/Results per page/)).toBeNull();
  });
});
