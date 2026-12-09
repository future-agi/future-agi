import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { renderWithRouter, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import ObserveToolbar from "../ObserveToolbar";

// The Observe toolbar (Trace/Spans, search, date, Filter, Bookmarked, Display,
// Evaluate) is wider than a phone and, beside the tabs, wider than the 1440
// content box. Its controls wrap onto more lines inside the width it gets
// instead of running past the screen edge and scrolling the page sideways;
// from md, where the toolbar sits at the right of its row, a wrapped line
// stays right-aligned.
// jsdom has no layout, so this pins the flex rules on the toolbar row.

vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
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
          />
        }
      />
    </Routes>,
    { route: "/dashboard/observe/project-1/llm-tracing" },
  );

describe("Observe toolbar fits the width it is given", () => {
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
