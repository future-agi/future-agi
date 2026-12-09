import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

// In the Create alert drawer at 390px the date ranges and the chart resize
// controls are whole 44px touch targets, but Refresh next to them was a 28px
// small button. Below sm Refresh is at least 44px tall too; from sm up it
// keeps its small size.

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

import AlertConfiguration from "../components/AlertConfiguration";

const PHONE = "@media(max-width:599.95px)";

describe("Alert preview Refresh on a phone", () => {
  it("is a 44px tall touch target below sm and unchanged from sm up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AlertConfiguration
          dateFilter={{ dateFilter: [], dateOption: "7D" }}
          setDateFilter={vi.fn()}
          footerContainer={document.createElement("div")}
        />
      </QueryClientProvider>,
    );
    const refresh = screen.getByRole("button", { name: /Refresh/ });
    const rules = rulesOf(refresh);
    expect(rules[PHONE]?.["min-height"]).toBe("44px");
    // The base (sm and up) height is not raised.
    expect(rules.base?.["min-height"]).toBeUndefined();
    const media = Object.keys(rules).filter((m) => m.includes("min-width"));
    expect(media).toEqual([]);
  });
});
