import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

// The date ranges above an alert's chart (Custom, Today, Yesterday, 7D, 30D,
// 3M, 6M, 12M) are wider than a 390px phone. Their strip cut the last ones
// off with no way to reach them, and in the Create Alerts drawer it also
// pushed Refresh off the right edge. Below sm the strip keeps every range at
// its own width and scrolls sideways, and Refresh wraps under it. From sm up
// nothing changes.

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: {
    project: {
      getAlertGraph: (id) => `/alerts/${id}/graph/`,
      previewAlertGraph: () => "/alerts/preview/",
    },
  },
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
vi.mock("../components/AlertSettingsForm", () => ({ default: () => null }));
vi.mock("../components/DuplicateALert", () => ({ default: () => null }));
vi.mock("../components/AlertsSheetView/Issues", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/AlertDetails", () => ({
  default: () => null,
}));
vi.mock("../useMuteAlerMutation", () => ({
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    openCreateAlerts: false,
    openSheetView: "alert-1",
    alertType: "count_of_errors",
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
import AlertConfiguration from "../components/AlertConfiguration";

const PHONE = "@media(max-width:599.95px)";

const withQuery = (ui) =>
  render(
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>,
  );

// The box around the date ranges that sizes to them, and the box around that
// which scrolls.
const strip = () => {
  const sizer = screen.getByTestId("date-controls").parentElement;
  return { sizer, scroller: sizer.parentElement };
};

const expectScrollingStrip = () => {
  const { sizer, scroller } = strip();
  expect(rulesOf(sizer)[PHONE]?.width).toBe("max-content");
  const phone = rulesOf(scroller)[PHONE] ?? {};
  expect(phone["overflow-x"]).toBe("auto");
  expect(phone["max-width"]).toBe("100%");
  // Nothing from sm up.
  for (const el of [sizer, scroller]) {
    const media = Object.keys(rulesOf(el)).filter((m) =>
      m.includes("min-width"),
    );
    expect(media).toEqual([]);
  }
};

describe("Alert date ranges on a phone", () => {
  it("scroll sideways on the alert details page so 6M and 12M stay reachable", () => {
    withQuery(<AlertsSheetView />);
    expectScrollingStrip();
  });

  it("scroll sideways in the Create Alerts drawer and Refresh wraps under them", () => {
    withQuery(
      <AlertConfiguration
        dateFilter={{ dateFilter: [], dateOption: "7D" }}
        setDateFilter={vi.fn()}
      />,
    );
    expectScrollingStrip();

    const { scroller } = strip();
    const row = scroller.parentElement;
    const refresh = screen.getByRole("button", { name: /Refresh/ });
    expect(row.contains(refresh)).toBe(true);
    expect(rulesOf(row)[PHONE]?.["flex-wrap"]).toBe("wrap");
  });
});
