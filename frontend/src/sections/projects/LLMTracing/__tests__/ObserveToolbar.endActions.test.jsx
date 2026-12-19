import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { renderWithRouter, screen } from "src/utils/test-utils";
import ObserveToolbar from "../ObserveToolbar";

// A view's own actions sit at the end of its toolbar row, after Evaluate:
// Users' "Open Topics" shares the row, as Query's does in its header,
// instead of taking a row of its own under the toolbar.

vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../tabStore", () => ({
  useTabStoreShallow: (selector) => selector({ openCreateModal: vi.fn() }),
}));

const baseProps = {
  inline: true,
  dateLabel: "Past 7D",
  dateFilter: { dateOption: "7D" },
  columns: [],
  cellHeight: "Short",
  viewMode: "graph",
  isFilterOpen: false,
  // Evaluate shows with at least one of its actions.
  onAddEvals: () => {},
};

const renderUsers = (props) =>
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/observe/:observeId/*"
        element={<ObserveToolbar {...baseProps} mode="users" {...props} />}
      />
    </Routes>,
    { route: "/dashboard/observe/project-1/users" },
  );

describe("a view's own actions in the Observe toolbar", () => {
  it("end the row, after Evaluate", () => {
    renderUsers({
      selectedCount: 0,
      endActions: <button type="button">Open Topics</button>,
    });
    const evaluate = screen.getByRole("button", { name: "Evaluate" });
    const end = screen.getByRole("button", { name: "Open Topics" });
    expect(
      evaluate.compareDocumentPosition(end) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Both in the one toolbar row.
    expect(evaluate.parentElement).toBe(end.parentElement);
  });

  it("are not shown while rows are selected", () => {
    renderUsers({
      selectedCount: 2,
      endActions: <button type="button">Open Topics</button>,
    });
    expect(screen.queryByRole("button", { name: "Open Topics" })).toBeNull();
  });
});
