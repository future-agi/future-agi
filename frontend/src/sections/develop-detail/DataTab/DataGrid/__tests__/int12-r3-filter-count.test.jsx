// Filter is the toolbar's one way in to filtering, so its badge counts an
// active expression (the Filter panel's Expression mode) with the column
// filters.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const h = vi.hoisted(() => ({ view: {} }));
vi.mock("../useDataGridView", () => ({
  useDataGridView: () => h.view,
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, () => {}],
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));

import useDataToolbarView from "../useDataToolbarView";
import { useDevelopFilterStore } from "../../../states";

const wrapper = ({ children }) => <MemoryRouter>{children}</MemoryRouter>;
const VALUED = {
  id: "f1",
  columnId: "c-q",
  filterConfig: { filterType: "text", filterOp: "equals", filterValue: "x" },
};

afterEach(() => {
  cleanup();
  h.view = {};
  useDevelopFilterStore.setState({ filters: [] });
});

describe("Filter badge count", () => {
  it("counts an active expression as one filter", () => {
    h.view = { expression: "len(question) > 3" };
    useDevelopFilterStore.setState({ filters: [] });
    const { result } = renderHook(() => useDataToolbarView("d1"), { wrapper });
    expect(result.current.activeFilters).toBe(1);
  });

  it("adds the expression to the column filters with a value", () => {
    h.view = { expression: "len(question) > 3" };
    useDevelopFilterStore.setState({ filters: [VALUED] });
    const { result } = renderHook(() => useDataToolbarView("d1"), { wrapper });
    expect(result.current.activeFilters).toBe(2);
  });

  it("counts only column filters when no expression is set", () => {
    useDevelopFilterStore.setState({ filters: [VALUED] });
    const { result } = renderHook(() => useDataToolbarView("d1"), { wrapper });
    expect(result.current.activeFilters).toBe(1);
  });
});
