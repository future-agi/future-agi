import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

import Actions from "../components/AlertsListView/Actions";

// On a 390px phone the Alerts list toolbar kept the 250px search box, Filter,
// Columns, View Docs and Create alert on one row, so View Docs and Create alert
// sat past the right edge of the screen. Below sm the search box takes its
// own row and the buttons wrap under it, right-aligned, so Create alert stays on
// screen. From sm up the toolbar is one row as before.

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("../components/AlertsListView/RowActions", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/common", () => ({
  useProjectList: () => ({ data: [] }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: { createNewAlertClicked: "create_new_alert_clicked" },
  PropertyName: { click: "click" },
  trackEvent: () => {},
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    searchQuery: "",
    onSearchQueryChange: () => {},
    handleStartCreatingAlerts: () => {},
    selectedRows: [],
    columns: [],
    setColumns: () => {},
    selectedAll: false,
    setCurrentTab: () => {},
    selectedProject: "project-1",
    handleOpenProjectModal: () => {},
    mainPage: false,
  }),
}));
vi.mock("../store/useAlertFilterStore", () => ({
  useAlertFilterShallow: () => ({
    activeFilters: [],
    hasValidFilters: false,
    setActiveFilters: () => {},
    setProjectOptions: () => {},
  }),
  useAlertFilterFields: () => [],
}));

const PHONE = "@media(max-width:599.95px)";

const newAlert = () => screen.getByRole("button", { name: "Create alert" });
const search = () =>
  screen.getByPlaceholderText("Search").closest(".MuiFormControl-root");

describe("Alerts list toolbar on a phone", () => {
  it("wraps the toolbar below sm so Create alert stays on screen, one row from sm up", () => {
    render(<Actions />);
    const toolbar = search().parentElement;
    expect(toolbar.contains(newAlert())).toBe(true);

    const phone = rulesOf(toolbar)[PHONE] ?? {};
    expect(phone["flex-wrap"]).toBe("wrap");

    // From sm up: the one-row toolbar with the 250px search box, as before.
    const rules = rulesOf(toolbar);
    expect(rules.base["flex-wrap"]).toBeUndefined();
    expect(rules.base["justify-content"]).toBe("space-between");
    expect(Object.keys(rules).filter((m) => m.includes("min-width"))).toEqual(
      [],
    );
    expect(rulesOf(search()).base["min-width"]).toBe("250px");
  });

  it("gives the search box its own full row instead of a 250px minimum", () => {
    render(<Actions />);
    const phone = rulesOf(search())[PHONE] ?? {};
    expect(phone["min-width"]).toBe("0");
    expect(phone.flex).toBe("1 1 100%");
  });

  it("keeps the buttons right-aligned on their own row", () => {
    render(<Actions />);
    const toolbar = search().parentElement;
    const buttons = [...toolbar.children].find((child) =>
      child.contains(newAlert()),
    );
    expect(buttons).not.toBe(search());
    expect(rulesOf(buttons)[PHONE]?.["margin-left"]).toBe("auto");
    expect(buttons.contains(screen.getByText("View Docs"))).toBe(true);
    expect(
      buttons.contains(screen.getByRole("button", { name: "Filter alerts" })),
    ).toBe(true);
  });
});
