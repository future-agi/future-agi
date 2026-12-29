import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import AlertsSheetView from "../components/AlertsSheetView/AlertsSheetView";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

const { apexChart } = vi.hoisted(() => ({
  apexChart: vi.fn(({ className }) => (
    // Apex writes its own inline minimum on the React chart's root.
    <div
      data-testid="apex-chart"
      className={className}
      style={{ minHeight: 315 }}
    />
  )),
}));

vi.mock("react-apexcharts", () => ({ default: apexChart }));
vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function TriggerGrid({ columnDefs }, _ref) {
      const actions = columnDefs?.find(({ field }) => field === "actions");
      const ActionCell = actions?.cellRenderer;
      return (
        <div data-testid="trigger-grid">
          {ActionCell && (
            <div
              className="ag-cell"
              role="gridcell"
              aria-label="Actions"
              tabIndex={0}
              onKeyDown={(event) => {
                // As in the grid, intercepted navigation keys don't tab into
                // a custom cell unless its column opts out of grid handling.
                if (
                  !actions.suppressKeyboardEvent?.({ event }) &&
                  event.key === "Tab"
                ) {
                  event.preventDefault();
                }
              }}
            >
              <ActionCell
                {...actions.cellRendererParams({ data: { resolved: false } })}
              />
            </div>
          )}
        </div>
      );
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
      data: { result: [{ timestamp: new Date().toISOString(), value: 250 }] },
    })),
  },
  endpoints: { project: { getAlertGraph: () => "/alerts/graph/" } },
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

const PHONE = "@media(max-width:599.95px)";
const realMatchMedia = window.matchMedia;

async function openDetails(width) {
  window.matchMedia = (query) => ({
    matches: width < 600 && /max-width:\s*599\.95px/.test(query),
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  });
  useAlertStore.setState({ openSheetView: "alert-1", openCreateAlerts: false });
  useAlertSheetStore.setState({
    alertRuleDetails: {
      id: "alert-1",
      name: "Slow LLM replies",
      project: "project-1",
      metricType: "llm_response_time",
    },
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AlertsSheetView />
    </QueryClientProvider>,
  );
  await screen.findByTestId("apex-chart", {}, { timeout: 10000 });
  await screen.findByTestId("trigger-grid", {}, { timeout: 10000 });
}

afterEach(() => {
  cleanup();
  window.matchMedia = realMatchMedia;
  apexChart.mockClear();
  resetAlertStoreState();
  resetAlertSheetStoreState();
});

// jsdom doesn't lay out media queries. Read the scoped rule for the real MUI
// ButtonGroup instead of testing a fake row that can't wrap its buttons.
function phoneRuleFor(element) {
  const matchingRules = [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .filter(
      (rule) => rule.conditionText?.replace(/\s+/g, "") === PHONE.slice(6),
    )
    .flatMap((rule) => [...rule.cssRules])
    .filter((rule) => rule.selectorText && element.matches(rule.selectorText));
  return matchingRules.at(-1)?.style;
}

const phoneStyleFor = (element, property) =>
  phoneRuleFor(element)?.getPropertyValue(property);
const legend = () => screen.getByText("Healthy").parentElement.parentElement;
const gridFrame = () => screen.getByTestId("trigger-grid").parentElement;
const apexLegend = () => apexChart.mock.lastCall[0].options.legend;

describe("alert details at 390 px", () => {
  it("wraps the date buttons inside the strip and keeps each in tab order", async () => {
    await openDetails(390);
    const group = screen.getByRole("group");
    const dates = [
      "Custom",
      "Today",
      "Yesterday",
      "7D",
      "30D",
      "3M",
      "6M",
      "12M",
    ];
    expect(phoneStyleFor(group, "flex-wrap")).toBe("wrap");
    // The strip's intrinsic width has to be capped for wrapping to occur.
    let sizer = group.parentElement;
    while (sizer && rulesOf(sizer)[PHONE]?.width !== "max-content") {
      sizer = sizer.parentElement;
    }
    expect(rulesOf(sizer)[PHONE]?.["max-width"]).toBe("100%");
    const firstDate = screen.getByRole("button", { name: dates[0] });
    act(() => firstDate.focus());
    const user = userEvent.setup();
    for (const name of dates.slice(1)) {
      await user.tab();
      expect(screen.getByRole("button", { name, exact: true })).toHaveFocus();
    }
  });

  it("puts the chart legend below the plot and the status key in wrapping flow", async () => {
    await openDetails(390);
    expect(apexLegend()).toMatchObject({
      position: "bottom",
      horizontalAlign: "left",
    });
    expect(rulesOf(legend())[PHONE]).toMatchObject({
      position: "static",
      "flex-wrap": "wrap",
    });
    const chartWrapper = legend().closest(".alert-chart-wrapper");
    expect(rulesOf(chartWrapper)[PHONE]?.height).toBe("auto");
    expect(
      screen.getByTestId("apex-chart").compareDocumentPosition(legend()) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("collapses the phone plot past Apex's inline minimum height and restores it", async () => {
    await openDetails(390);
    const plot = screen.getByTestId("apex-chart");
    expect(plot.style.minHeight).toBe("315px");
    expect(phoneStyleFor(plot, "min-height")).toBe("0");
    expect(phoneRuleFor(plot).getPropertyPriority("min-height")).toBe(
      "important",
    );
    const toggle = screen.getByRole("button", { name: "Toggle chart height" });
    const user = userEvent.setup();
    await user.click(toggle);
    expect(phoneStyleFor(plot, "height")).toBe("0px");
    expect(phoneStyleFor(plot, "visibility")).toBe("hidden");
    expect(screen.getByText("Healthy")).not.toBeVisible();
    expect(toggle).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(phoneStyleFor(plot, "height")).toBe("300px");
    expect(screen.getByText("Healthy")).toBeVisible();
  });

  it("resizes the phone plot and Apex together with the keyboard grip", async () => {
    await openDetails(390);
    const grip = screen.getByRole("slider", { name: "Chart height" });
    const toggle = screen.getByRole("button", { name: "Toggle chart height" });
    const user = userEvent.setup();
    act(() => toggle.focus());
    await user.tab();
    expect(grip).toHaveFocus();
    await user.keyboard("{ArrowDown>7/}");
    expect(grip).toHaveAttribute("aria-valuenow", "230");
    expect(apexChart.mock.lastCall[0].height).toBe(230);
    expect(phoneStyleFor(screen.getByTestId("apex-chart"), "height")).toBe(
      "230px",
    );
  });

  it("tabs into the trigger Actions button and opens its menu with the keyboard", async () => {
    await openDetails(390);
    const cell = screen.getByRole("gridcell", { name: "Actions" });
    const button = within(cell).getByRole("button");
    const user = userEvent.setup();
    act(() => cell.focus());
    await user.tab();
    expect(button).toHaveFocus();
    await user.keyboard("{Enter}");
    const viewTrace = await screen.findByRole("menuitem", {
      name: "View trace",
    });
    expect(viewTrace).toBeVisible();
    await user.keyboard("{Escape}");
    expect(button).toHaveFocus();
  });

  it("opens the trigger menu on Space release without choosing a menu item", async () => {
    await openDetails(390);
    const cell = screen.getByRole("gridcell", { name: "Actions" });
    const user = userEvent.setup();
    act(() => cell.focus());
    await user.keyboard("[Space>]");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    await user.keyboard("[/Space]");
    expect(
      await screen.findByRole("menuitem", { name: "Change to resolved" }),
    ).toBeVisible();
  });

  it("bounds the trigger grid inside the sheet gutter without widening the page", async () => {
    await openDetails(390);
    expect(rulesOf(gridFrame())[PHONE]).toMatchObject({
      "max-width": "100%",
      overflow: "hidden",
    });
    const paper = gridFrame().closest(".MuiDrawer-paper");
    expect(rulesOf(paper)[PHONE]?.["overflow-x"]).toBe("hidden");
  });

  it("keeps the top legends and the original trigger grid layout at 1440 px", async () => {
    await openDetails(1440);
    expect(apexLegend()).toMatchObject({
      position: "top",
      horizontalAlign: "left",
    });
    expect(rulesOf(legend()).base).toMatchObject({
      position: "absolute",
      top: "2px",
      right: "0",
    });
    expect(rulesOf(gridFrame()).base).toEqual({
      height: "calc(100vh - 215px)",
    });
  });
});
