import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

// On the alert details page the Issues panel has its own toolbar: a Search
// box and the filter and column buttons. On a 390px phone the panel is about
// 320px wide but the search box kept a 360px minimum, so its right edge was
// cut off and both buttons sat past the screen edge where nothing could
// reach them. Below sm the search shrinks to share the row and the buttons
// stay on screen; from sm up the toolbar is unchanged.

vi.mock("ag-grid-react", () => ({ AgGridReact: () => null }));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: { project: {} },
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    openSheetView: null,
    handleProjectChange: vi.fn(),
  }),
}));
vi.mock("../store/useAlertSheetFilterStore", () => ({
  useAlertSheetFilterShallow: () => ({
    activeFilters: [],
    hasValidFilters: false,
    setActiveFilters: vi.fn(),
  }),
}));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => ({
    columnDefs: [],
    columns: [],
    gridRef: { current: null },
    selectedRows: [],
    selectedAll: false,
    excludingIds: [],
    totalRows: 0,
    searchQuery: "",
    onSearchQueryChange: vi.fn(),
    setColumns: vi.fn(),
    setColumnDefs: vi.fn(),
    setSelectedAll: vi.fn(),
    setExcludingIds: vi.fn(),
    handleClearSelection: vi.fn(),
    setSelectedRows: vi.fn(),
    setTotalRows: vi.fn(),
    setAlertRuleDetails: vi.fn(),
    setGridRef: vi.fn(),
  }),
}));

import Issues from "../components/AlertsSheetView/Issues";

const PHONE = "@media(max-width:599.95px)";

const renderToolbar = () => {
  render(<Issues />);
  const search = screen
    .getByPlaceholderText("Search")
    .closest(".MuiTextField-root");
  const toolbar = search.parentElement;
  const buttons = toolbar.querySelector(".MuiIconButton-root").parentElement;
  return { toolbar, search, buttons };
};

describe("Alert details Issues toolbar on a phone", () => {
  it("lets the search box shrink below sm so the filter and column buttons stay on screen", () => {
    const { toolbar, search, buttons } = renderToolbar();
    expect(toolbar.contains(search)).toBe(true);
    expect(buttons.querySelectorAll(".MuiIconButton-root")).toHaveLength(2);

    const phone = rulesOf(search)[PHONE] ?? {};
    expect(phone["min-width"]).toBe("0");
    expect(phone.flex).toBe("1 1 200px");

    // The buttons keep their size at the end of the row.
    const buttonsPhone = rulesOf(buttons)[PHONE] ?? {};
    expect(buttonsPhone["flex-shrink"]).toBe("0");
    expect(buttonsPhone["margin-left"]).toBe("auto");

    // From sm up the search keeps its 360px minimum and nothing else is
    // added for wider screens.
    const rules = rulesOf(search);
    expect(rules.base["min-width"]).toBe("360px");
    expect(Object.keys(rules).filter((m) => m.includes("min-width"))).toEqual(
      [],
    );
  });

  it("wraps the toolbar below sm and keeps one row from sm up", () => {
    const { toolbar } = renderToolbar();
    const rules = rulesOf(toolbar);
    expect(rules[PHONE]?.["flex-wrap"]).toBe("wrap");
    expect(rules[PHONE]?.gap).toBe("12px");
    expect(rules.base["flex-wrap"]).toBeUndefined();
    expect(rules.base["justify-content"]).toBe("space-between");
    expect(Object.keys(rules).filter((m) => m.includes("min-width"))).toEqual(
      [],
    );
  });
});
