import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render } from "src/utils/test-utils";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: { project: { getAlertGraph: (id) => `/alerts/${id}/graph/` } },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: () => <div data-testid="date-controls" />,
}));
vi.mock("../components/AlertsChart", () => ({ default: () => null }));
vi.mock("../components/DuplicateALert", () => ({ default: () => null }));
vi.mock("../components/AlertsSheetView/Issues", () => ({
  default: () => <div data-testid="issues-panel" />,
}));
vi.mock("../components/AlertsSheetView/AlertDetails", () => ({
  default: () => <div data-testid="rule-details-panel" />,
}));
vi.mock("../useMuteAlerMutation", () => ({
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    openCreateAlerts: false,
    openSheetView: "alert-1",
    handleCloseSheetView: vi.fn(),
    handleProjectChange: vi.fn(),
    handleStartCreatingAlerts: vi.fn(),
    setCurrentTab: vi.fn(),
    setOpenCreateAlerts: vi.fn(),
    mainPage: false,
    refreshGrid: vi.fn(),
  }),
}));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => ({
    handleViewTrace: vi.fn(),
    alertRuleDetails: {
      id: "alert-1",
      name: "Slow LLM replies",
      project: "project-1",
    },
    refreshGrid: vi.fn(),
    setAlertRuleDetails: vi.fn(),
  }),
}));

import AlertsSheetView from "../components/AlertsSheetView/AlertsSheetView";

// Every CSS rule emotion inserted, as text.
const cssText = () =>
  Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules ?? []))
    .map((rule) => rule.cssText.replace(/\s+/g, ""))
    .join("\n");

// The media-query declarations that apply to `el` by one of its classes.
const mediaRulesFor = (el) => {
  const classes = Array.from(el.classList).map((c) => `.${c}`);
  return cssText()
    .split("\n")
    .filter(
      (line) =>
        line.startsWith("@media") &&
        classes.some((c) => line.includes(`${c}{`)),
    )
    .join("");
};

const renderSheet = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AlertsSheetView />
    </QueryClientProvider>,
  );

const action = (name) =>
  document.querySelector(`[data-alert-sheet-action="${name}"]`);

describe("Alert details page at phone width", () => {
  it("wraps the Mute, Duplicate, View Trace and Edit Rule buttons instead of pushing them off screen", async () => {
    renderSheet();
    const actions = action("edit").parentElement;
    expect(actions.contains(action("mute"))).toBe(true);
    expect(actions.contains(action("duplicate"))).toBe(true);
    expect(actions.contains(action("view-trace"))).toBe(true);

    const actionRules = mediaRulesFor(actions);
    expect(actionRules).toMatch(/@media\(min-width:0px\)\{[^}]*flex-wrap:wrap/);
    expect(actionRules).toMatch(
      /@media\(min-width:900px\)\{[^}]*flex-wrap:nowrap/,
    );

    // The date controls and the buttons share one row on a desktop and wrap
    // onto two rows on a phone.
    const row = actions.parentElement;
    const rowRules = mediaRulesFor(row);
    expect(rowRules).toMatch(/@media\(min-width:0px\)\{[^}]*flex-wrap:wrap/);
    expect(rowRules).toMatch(
      /@media\(min-width:900px\)\{[^}]*flex-wrap:nowrap/,
    );
  });

  it("gives the Alert Rule Details panel the full width below md", async () => {
    const { findByTestId } = renderSheet();
    const panel = (await findByTestId("rule-details-panel")).closest(
      ".MuiGrid-item",
    );
    expect(panel).toHaveClass("MuiGrid-grid-xs-12");
    expect(panel).toHaveClass("MuiGrid-grid-md-3.5");

    const issues = (await findByTestId("issues-panel")).closest(
      ".MuiGrid-item",
    );
    expect(issues).toHaveClass("MuiGrid-grid-xs-12");
    expect(issues).toHaveClass("MuiGrid-grid-md-8.5");
  });
});
