import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";
import AlertsSheetView from "../components/AlertsSheetView/AlertsSheetView";
import ConfirmAlertsDialog from "../components/ConfirmAlertsDialog";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

vi.mock("react-apexcharts", () => ({
  default: () => <div data-testid="apex-chart" />,
}));
vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function TriggerGrid(_props, _ref) {
      return <div data-testid="trigger-grid" />;
    }),
  };
});
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async () => ({
      data: { result: [] },
    })),
    delete: vi.fn(),
    post: vi.fn(),
  },
  endpoints: {
    project: {
      getAlertGraph: () => "/alerts/graph/",
      createMonitor: "/alerts/",
      muteAlerts: "/alerts/mute/",
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../useMuteAlerMutation", () => ({
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../components/DuplicateALert", () => ({ default: () => null }));
vi.mock("../components/AlertsSheetView/AlertDetails", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsSheetView/Issues", () => ({
  default: () => null,
}));

const LONG_NAME =
  "walk7-g2-alert-390-very-long-unbroken-alert-name-west-prod01";
const ZERO = /^0(px)?$/;
const css = (element, property) =>
  window.getComputedStyle(element).getPropertyValue(property);
const realMatchMedia = window.matchMedia;

beforeEach(() => {
  window.matchMedia = (query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  });
});

afterEach(() => {
  cleanup();
  window.matchMedia = realMatchMedia;
  resetAlertStoreState();
  resetAlertSheetStoreState();
});

describe("alert names in the sheet header and confirm dialog at 390 px", () => {
  it("wraps a long unbroken alert name inside the sheet header without pushing Close off screen", async () => {
    useAlertStore.setState({ openSheetView: "alert-1", openCreateAlerts: false });
    useAlertSheetStore.setState({
      alertRuleDetails: {
        id: "alert-1",
        name: LONG_NAME,
        project: "project-1",
        metricType: "llm_response_time",
      },
    });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AlertsSheetView />
      </QueryClientProvider>,
    );

    const heading = await screen.findByText(LONG_NAME);
    const titleGroup = heading.parentElement;
    const closeButton = document.querySelector('[data-alert-sheet-action="close"]');

    expect(heading).toHaveAttribute("title", LONG_NAME);
    expect(css(heading, "overflow-wrap")).toBe("anywhere");
    expect(css(heading, "min-width")).toMatch(ZERO);
    expect(css(titleGroup, "min-width")).toMatch(ZERO);
    expect(css(closeButton, "flex-shrink")).toBe("0");
  });

  it("fits the confirm dialog inside 390 px and wraps long unbroken alert names", () => {
    useAlertStore.setState({
      selectedRows: [{ id: "alert-1", name: LONG_NAME, isMute: false }],
    });
    useAlertStore.getState().handleOpenActionModal("delete");
    render(<ConfirmAlertsDialog />);

    const paper = document.querySelector(".MuiDialog-paper");
    const rules = rulesOf(paper);
    expect(cssPx(rules.base["min-width"], 390)).toBeLessThanOrEqual(390 - 32);
    expect(cssPx(rules.base["min-width"], 1440)).toBe(560);

    const name = screen.getByText(LONG_NAME);
    const removeButton = name.parentElement.querySelector("button");
    expect(name).toHaveAttribute("title", LONG_NAME);
    expect(css(name, "overflow-wrap")).toBe("anywhere");
    expect(css(name, "min-width")).toMatch(ZERO);
    expect(css(removeButton, "flex-shrink")).toBe("0");
  });
});
