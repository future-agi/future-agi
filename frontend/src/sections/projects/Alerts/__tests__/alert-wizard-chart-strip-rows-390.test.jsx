import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import axios from "src/utils/axios";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

// Walk gdfa52b step 3 (b): at 390x844 the Create Alerts wizard's Chart height
// strip looked as if it sat over the date range buttons. Once the step was
// scrolled a little (filling Name scrolls it), the top row of ranges was cut
// off right under the strip's two round controls with no edge between them,
// so "Custom / Today / Yesterday / 7D / 30D" read as half covered.
// The strip is its own row above the step, closed by a divider line with room
// under its controls, and wraps rather than overflowing at 360. Nothing in the
// strip or the range group is lifted out of the flow, so scrolled ranges pass
// under a visible edge, never under the controls. jsdom has no layout, so this
// pins the layout contract; the real drawer, step, date presets and
// AlertsChart are rendered and only the Apex plot is replaced.

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ height, className, id }) => (
    <div className={className} id={id} data-plot-height={height} />
  ),
}));

const PHONE = "@media(max-width:599.95px)";
const LOAD = { timeout: 60000 };
const RANGES = ["Custom", "Today", "Yesterday", "7D", "30D", "3M", "6M", "12M"];

let queryClient;

const renderDrawer = ({ width, height }) => {
  window.matchMedia.mockImplementation((query) => {
    const maxHeight = /max-height:\s*([\d.]+)px/.exec(query);
    return {
      matches:
        width < 600 &&
        /max-width:\s*599\.95px/.test(query) &&
        (!maxHeight || height <= Number(maxHeight[1])),
      media: query,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
  });
  useAlertStore.setState({
    mainPage: true,
    selectedProject: "project-1",
    alertType: "count_of_errors",
  });
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <CreateAlertsDrawer open />
    </QueryClientProvider>,
  );
};

const openStep2 = async (size) => {
  renderDrawer(size);
  fireEvent.click(await screen.findByRole("button", { name: "Next" }, LOAD));
  await screen.findByRole("button", { name: "Create Alert" }, LOAD);
  const grip = await screen.findByRole(
    "slider",
    { name: "Chart height" },
    LOAD,
  );
  const toggle = screen.getByRole("button", { name: "Toggle chart height" });
  const strip = document.querySelector("[data-alert-chart-strip]");
  const port = document.querySelector("[data-alert-step-scrollport]");
  const ranges = RANGES.map((name) => screen.getByRole("button", { name }));
  return { grip, toggle, strip, port, ranges };
};

// What a phone gets: the base rules with the phone media rules on top.
const phoneRules = (element) => ({
  ...rulesOf(element).base,
  ...rulesOf(element)[PHONE],
});

const OUT_OF_FLOW = ["absolute", "fixed", "sticky"];

const expectInFlow = (element, label) => {
  const rules = phoneRules(element);
  expect(OUT_OF_FLOW, `${label} must stay in the flow`).not.toContain(
    rules.position,
  );
  for (const side of ["margin-top", "margin-bottom", "margin"]) {
    expect(
      String(rules[side] ?? "").startsWith("-"),
      `${label} must not be pulled over its neighbours (${side})`,
    ).toBe(false);
  }
};

beforeEach(() => {
  resetAlertStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: [] } });
});

afterEach(() => {
  cleanup();
  queryClient?.clear();
  resetAlertStoreState();
  window.matchMedia.mockReset();
  vi.restoreAllMocks();
});

describe.each([
  { width: 390, height: 844 },
  { width: 360, height: 640 },
])("Alert wizard Chart height strip and date ranges at $width wide", (size) => {
  it("keeps the strip in its own row above the step that holds every range", async () => {
    const { grip, toggle, strip, port, ranges } = await openStep2(size);
    expect(strip).not.toBeNull();
    expect(strip).toContainElement(grip);
    expect(strip).toContainElement(toggle);
    // Two stacked flow rows: the strip, then the step with the ranges.
    expect(strip.parentElement).toBe(port.parentElement);
    expect(rulesOf(strip.parentElement).base["flex-direction"]).toBe("column");
    expect(strip.nextElementSibling).toBe(port);
    for (const range of ranges) {
      expect(port).toContainElement(range);
      expect(strip).not.toContainElement(range);
    }
    expectInFlow(strip, "The strip");
    expectInFlow(grip, "Chart height");
    expectInFlow(toggle, "Toggle chart height");
    for (const range of ranges) expectInFlow(range, range.textContent);
    expectInFlow(ranges[0].closest(".MuiButtonGroup-root"), "The range group");
  }, 120000);

  it("closes the strip with a divider line below its controls so scrolled ranges pass under an edge", async () => {
    const { strip } = await openStep2(size);
    const rules = phoneRules(strip);
    expect(rules["border-bottom"]).toMatch(/^1px solid/);
    expect(rules["border-color"]).toBeTruthy();
    expect(rules["padding-bottom"]).toBe("8px");
    // The controls and the caption wrap inside the drawer at 360.
    expect(rules["flex-wrap"]).toBe("wrap");
    expect(rules["min-width"]).toBe("0");
  }, 120000);
});
