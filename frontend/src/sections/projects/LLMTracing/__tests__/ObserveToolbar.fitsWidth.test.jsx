import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { renderWithRouter, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import ObserveToolbar from "../ObserveToolbar";

// The Observe toolbar (search, Trace/Spans, date, Filter, Bookmarked, Display,
// Export, Evaluate) stands beside the tabs on one line from 1280: Bookmarked
// and Export are icons there, and the search gives way. Where it has a line of
// its own, it fills that line. Narrower still, its controls wrap inside the
// width it gets instead of running past the screen edge and scrolling the page
// sideways; from md a wrapped line stays right-aligned.
// jsdom has no layout, so this pins the flex rules on the toolbar row.

vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("../BulkExportButton", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../tabStore", () => ({
  useTabStoreShallow: (selector) => selector({ openCreateModal: vi.fn() }),
}));

const renderToolbar = () =>
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/observe/:observeId/*"
        element={
          <ObserveToolbar
            inline
            mode="traces"
            dateLabel="Past 7D"
            dateFilter={{ dateOption: "7D" }}
            columns={[]}
            cellHeight="Short"
            viewMode="graph"
            selectedCount={0}
            isFilterOpen={false}
            groupBy="trace"
            onGroupByChange={() => {}}
            onToggleBookmarked={() => {}}
            onInputOutputSearchChange={() => {}}
            bulkExport={{ projectId: "project-1", rowType: "trace" }}
          />
        }
      />
    </Routes>,
    { route: "/dashboard/observe/project-1/llm-tracing" },
  );

describe("Observe toolbar fits the width it is given", () => {
  it.each(["Bookmarked", "Export"])(
    "shows %s as an icon that says its name",
    async (name) => {
      const user = userEvent.setup();
      renderToolbar();
      const button = screen.getByRole("button", { name });
      expect(button).toHaveTextContent("");
      await user.hover(button);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(name);
    },
  );

  it("puts the search before Trace / Spans, and both before the date", () => {
    renderToolbar();
    const search = screen.getByRole("textbox", {
      name: "Search input or output",
    });
    const toggle = screen.getByRole("group", { name: "Group traces by" });
    const date = screen.getByRole("button", { name: "Past 7D" });
    const { DOCUMENT_POSITION_FOLLOWING: after } = Node;
    expect(search.compareDocumentPosition(toggle) & after).toBeTruthy();
    expect(toggle.compareDocumentPosition(date) & after).toBeTruthy();
  });

  it("wraps its controls onto more lines instead of running past the screen", () => {
    renderToolbar();
    const row = screen.getByRole("button", { name: "Filter" }).parentElement;
    expect(row).toContainElement(
      screen.getByRole("button", { name: "Bookmarked" }),
    );
    expect(row).toContainElement(
      screen.getByRole("button", { name: "Display" }),
    );
    const { base } = rulesOf(row);
    expect(base["flex-wrap"]).toBe("wrap");
    expect(base["min-width"]).toBe("0");
    expect(base["max-width"]).toBe("100%");
  });

  it("keeps a wrapped line right-aligned under the line above it from md", () => {
    renderToolbar();
    const row = screen.getByRole("button", { name: "Filter" }).parentElement;
    const rules = rulesOf(row);
    expect(rules.base["justify-content"]).toBeUndefined();
    expect(rules["@media(min-width:900px)"]?.["justify-content"]).toBe(
      "flex-end",
    );
  });
});
