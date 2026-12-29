import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { ROW_HEIGHT } from "src/theme/sizes";
import AlertsListView from "../components/AlertsListView/AlertsListView";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import { resetAlertFilterStoreState } from "../store/useAlertFilterStore";

const grid = vi.hoisted(() => ({ rowHeight: 0 }));

// jsdom has no grid layout. Render the name column with the same row data the
// grid gets and capture the row height passed to the grid.
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, columns, rowHeight }) => {
    grid.rowHeight = rowHeight;
    const nameColumn = columns.find(({ id }) => id === "name");
    return data.map((original) => (
      <div key={original.id}>
        {nameColumn.cell({ getValue: () => original.name, row: { original } })}
      </div>
    ));
  },
  DataTablePagination: () => null,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/projects/LLMTracing/common", () => ({
  useProjectList: () => ({}),
}));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertsSheetView", () => ({
  default: () => null,
}));

const alerts = [
  { id: "a", name: "walk7-g2-alert-390", isMute: true },
  { id: "b", name: "walk7-g2-alert-1440" },
  { id: "west", name: "walk7-g2-alert-west-prod01" },
  { id: "east", name: "walk7-g2-alert-east-prod01" },
];

const css = (element, property) =>
  window.getComputedStyle(element).getPropertyValue(property);

let client;

function renderList(width, { rows = alerts, selected = false } = {}) {
  if (selected) useAlertStore.setState({ selectedRows: [rows[0]] });
  vi.stubGlobal("matchMedia", (query) => ({
    matches: query === "(max-width:599.95px)" && width <= 599.95,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  vi.spyOn(axios, "get").mockResolvedValue({
    data: {
      result: { table: rows, metadata: { total_rows: rows.length } },
    },
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AlertsListView />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  resetAlertStoreState();
  resetAlertFilterStoreState();
});

describe("Alerts list name at 390 px", () => {
  it("wraps complete names even when they share the same ending", async () => {
    renderList(390);

    for (const alert of alerts) {
      const name = await screen.findByTitle(alert.name);
      expect(css(name, "white-space")).toBe("normal");
      expect(css(name, "overflow-wrap")).toBe("anywhere");
      expect(css(name, "-webkit-line-clamp")).toBe("2");
      expect(name).toHaveAttribute("data-alert-row-id", alert.id);
      expect(name.firstChild.textContent).toBe(alert.name);
    }
    expect(grid.rowHeight).toBe(ROW_HEIGHT.twoLine);
  });

  it("gives an earlier-rule alert the same row height as a current one", async () => {
    const earlierAlert = {
      ...alerts[2],
      threshold_type: "percentage_change",
      threshold_rule: "earlier",
    };
    renderList(390, { rows: [earlierAlert, alerts[3]] });

    expect(await screen.findByTitle(earlierAlert.name)).toBeVisible();
    expect(
      screen.queryByText("Uses the rule it was saved with"),
    ).not.toBeInTheDocument();
    expect(grid.rowHeight).toBe(ROW_HEIGHT.twoLine);
  });

  it.each([
    ["standard", false, "Create alert"],
    ["selection", true, "Unmute"],
  ])(
    "reflows the %s toolbar beneath the search box",
    (_label, selected, action) => {
      renderList(390, { selected });

      const search = screen
        .getByRole("textbox", { name: "" })
        .closest(".MuiFormControl-root");
      const toolbar = search.parentElement;
      expect(css(toolbar, "flex-wrap")).toBe("wrap");
      expect(css(search, "flex-basis")).toBe("100%");
      expect(toolbar).toContainElement(
        screen.getByRole("button", { name: action }),
      );
    },
  );

  it.each([600, 1440])(
    "keeps the single-line end ellipsis at %i px",
    async (width) => {
      renderList(width);

      for (const alert of alerts) {
        const name = await screen.findByText(alert.name);
        expect(name).toHaveAttribute("title", alert.name);
        expect(name.children).toHaveLength(0);
        expect(css(name, "overflow")).toBe("hidden");
        expect(css(name, "text-overflow")).toBe("ellipsis");
        expect(css(name, "white-space")).toBe("nowrap");
      }
    },
  );
});
