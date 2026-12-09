import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import axios from "src/utils/axios";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

// OME-146 L-28 (r6 block): in the Create Alerts wizard on a 390x600 phone,
// growing the chart by keyboard, touch or mouse must never move or hide the
// Chart height grip or Toggle chart height. Both live in the step-owned strip
// outside the plot and the step scrollport; a resize changes only the plot
// height and its ARIA, keeps the same nodes, focus and step scroll, and
// leaves Create Alert in the footer. The real drawer, form, date presets and
// AlertsChart are rendered; only the Apex plot is replaced (jsdom can't draw).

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

beforeAll(() => {
  // jsdom has neither pointer events nor pointer capture.
  if (!window.PointerEvent) {
    class PointerEvent extends MouseEvent {
      constructor(type, init = {}) {
        super(type, init);
        this.pointerId = init.pointerId ?? 1;
        this.pointerType = init.pointerType ?? "mouse";
      }
    }
    window.PointerEvent = PointerEvent;
  }
});

let queryClient;
let captured;

const renderDrawer = ({ width = 390, height = 600 } = {}) => {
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
  const submit = await screen.findByRole(
    "button",
    { name: "Create Alert" },
    LOAD,
  );
  const grip = await screen.findByRole(
    "slider",
    { name: "Chart height" },
    LOAD,
  );
  const toggle = screen.getByRole("button", { name: "Toggle chart height" });
  const plot = document.querySelector(".alert-chart-plot");
  const port = document.querySelector("[data-alert-step-scrollport]");
  return { submit, grip, toggle, plot, port };
};

// Both controls sit together in one strip that is neither in the plot's
// wrapper nor in the step scrollport, between the header and the step.
const expectControlsInStrip = ({ grip, toggle, plot, port, submit }) => {
  expect(
    grip.closest(".alert-chart-wrapper"),
    "The grip must not ride on the growing plot",
  ).toBeNull();
  expect(toggle.closest(".alert-chart-wrapper")).toBeNull();
  const strip = grip.parentElement;
  expect(strip).toBe(toggle.parentElement);
  expect(strip).toHaveAttribute("data-alert-chart-strip");
  expect(port, "The step must scroll in its own box").not.toBeNull();
  expect(port).not.toContainElement(strip);
  expect(strip.nextElementSibling).toBe(port);
  expect(port).toContainElement(plot);
  // Create Alert stays in the footer below the step, enabled.
  const footer = submit.closest("footer");
  expect(footer).not.toBeNull();
  expect(port.nextElementSibling).toBe(footer);
  expect(submit).toBeEnabled();
};

const expectHeight = ({ grip, plot }, px) => {
  expect(grip).toHaveAttribute("aria-valuenow", String(px));
  expect(grip).toHaveAttribute("aria-valuetext", `${px} pixels`);
  expect(plot).toHaveAttribute("data-plot-height", String(px));
  expect(rulesOf(plot.parentElement)[PHONE]?.["min-width"]).toBe("0");
};

const pointer = (type, target, init) =>
  fireEvent(
    target,
    new window.PointerEvent(type, {
      bubbles: true,
      cancelable: true,
      button: 0,
      ...init,
    }),
  );

beforeEach(() => {
  resetAlertStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: [] } });
  captured = new Set();
  Element.prototype.setPointerCapture = vi.fn(function capture(id) {
    captured.add(id);
  });
  Element.prototype.hasPointerCapture = vi.fn((id) => captured.has(id));
  Element.prototype.releasePointerCapture = vi.fn((id) => {
    captured.delete(id);
  });
});

afterEach(() => {
  cleanup();
  queryClient?.clear();
  resetAlertStoreState();
  window.matchMedia.mockReset();
  vi.restoreAllMocks();
  delete Element.prototype.setPointerCapture;
  delete Element.prototype.hasPointerCapture;
  delete Element.prototype.releasePointerCapture;
});

describe("OME-146 L-28 wizard chart height at 390x600", () => {
  it("starts the short-phone chart at 200px and taller phones at 300px", async () => {
    const short = await openStep2();
    expectHeight(short, 200);
    expect(short.grip).toHaveAttribute("aria-orientation", "vertical");
    expect(short.grip).toHaveAttribute("aria-valuemin", "180");
    expect(short.grip).toHaveAttribute("aria-valuemax", "300");
    cleanup();
    resetAlertStoreState();
    const tall = await openStep2({ width: 390, height: 844 });
    expectHeight(tall, 300);
  }, 180000);

  it("keeps both controls in the strip while the keyboard grows the plot with End and ArrowUp", async () => {
    const step = await openStep2();
    const { grip, toggle, port } = step;
    expectControlsInStrip(step);
    port.scrollTop = 40;
    grip.focus();

    // Home sets the same below-max start as the touch and mouse cases.
    expect(fireEvent.keyDown(grip, { key: "Home" })).toBe(false);
    expectHeight(step, 180);
    expect(fireEvent.keyDown(grip, { key: "End" })).toBe(false);
    expectHeight(step, 300);
    expectControlsInStrip(step);

    fireEvent.keyDown(grip, { key: "Home" });
    for (let press = 0; press < 12; press += 1) {
      // Each resize key is handled, so it can't scroll the step.
      expect(fireEvent.keyDown(grip, { key: "ArrowUp" })).toBe(false);
    }
    expectHeight(step, 300);
    fireEvent.keyDown(grip, { key: "ArrowRight" });
    expectHeight(step, 300);
    fireEvent.keyDown(grip, { key: "ArrowDown" });
    fireEvent.keyDown(grip, { key: "ArrowLeft" });
    expectHeight(step, 280);

    // Same nodes, same focus, same step scroll; nothing was corrected.
    expect(screen.getByRole("slider", { name: "Chart height" })).toBe(grip);
    expect(screen.getByRole("button", { name: "Toggle chart height" })).toBe(
      toggle,
    );
    expect(document.activeElement).toBe(grip);
    expect(port.scrollTop).toBe(40);
    expectControlsInStrip(step);
  }, 90000);

  it("keeps both controls in the strip during and after a touch drag on the grip", async () => {
    const step = await openStep2();
    const { grip, toggle, port } = step;
    // (BASE has no step scrollport; its paper is the scroller.)
    if (port) port.scrollTop = 40;
    fireEvent.keyDown(grip, { key: "Home" });
    expectHeight(step, 180);

    pointer("pointerdown", grip, {
      pointerId: 7,
      pointerType: "touch",
      clientY: 100,
    });
    expect(Element.prototype.setPointerCapture).toHaveBeenCalledWith(7);
    pointer("pointermove", grip, {
      pointerId: 7,
      pointerType: "touch",
      clientY: 160,
    });
    expectHeight(step, 240);
    expectControlsInStrip(step);
    // Clamped to 300 from the pointer-down height.
    pointer("pointermove", grip, {
      pointerId: 7,
      pointerType: "touch",
      clientY: 900,
    });
    expectHeight(step, 300);
    expectControlsInStrip(step);

    // Cancel ends the drag; later moves no longer resize.
    pointer("pointercancel", grip, { pointerId: 7, pointerType: "touch" });
    pointer("pointermove", grip, {
      pointerId: 7,
      pointerType: "touch",
      clientY: 100,
    });
    expectHeight(step, 300);
    expect(screen.getByRole("slider", { name: "Chart height" })).toBe(grip);
    expect(screen.getByRole("button", { name: "Toggle chart height" })).toBe(
      toggle,
    );
    expect(port.scrollTop).toBe(40);
    expectControlsInStrip(step);

    // Only the grip blocks touch scrolling; the step still scrolls.
    expect(rulesOf(grip)[PHONE]?.["touch-action"]).toBe("none");
    expect(rulesOf(port).base["touch-action"]).toBeUndefined();
    expect(rulesOf(port).base["overflow-y"]).toBe("auto");
  }, 90000);

  it("keeps both controls in the strip during and after mouse drags beyond the grip", async () => {
    const step = await openStep2();
    const { grip, toggle, port } = step;
    // (BASE has no step scrollport; its paper is the scroller.)
    if (port) port.scrollTop = 40;
    fireEvent.keyDown(grip, { key: "Home" });
    expectHeight(step, 180);

    pointer("pointerdown", grip, {
      pointerId: 3,
      pointerType: "mouse",
      clientY: 50,
    });
    // Far outside the grip's own box: capture keeps the drag on the grip.
    pointer("pointermove", grip, {
      pointerId: 3,
      pointerType: "mouse",
      clientY: 650,
    });
    expectHeight(step, 300);
    expectControlsInStrip(step);
    pointer("pointerup", grip, { pointerId: 3, pointerType: "mouse" });
    expect(captured.has(3)).toBe(false);
    pointer("pointermove", grip, {
      pointerId: 3,
      pointerType: "mouse",
      clientY: 50,
    });
    expectHeight(step, 300);

    // A second drag, upward, shrinks the plot.
    pointer("pointerdown", grip, {
      pointerId: 4,
      pointerType: "mouse",
      clientY: 500,
    });
    pointer("pointermove", grip, {
      pointerId: 4,
      pointerType: "mouse",
      clientY: 400,
    });
    expectHeight(step, 200);
    pointer("lostpointercapture", grip, { pointerId: 4, pointerType: "mouse" });
    pointer("pointermove", grip, {
      pointerId: 4,
      pointerType: "mouse",
      clientY: 900,
    });
    expectHeight(step, 200);

    expect(screen.getByRole("slider", { name: "Chart height" })).toBe(grip);
    expect(screen.getByRole("button", { name: "Toggle chart height" })).toBe(
      toggle,
    );
    expect(port.scrollTop).toBe(40);
    expectControlsInStrip(step);
  }, 90000);

  it("collapses and reopens the plot from the same focused toggle at the starting height", async () => {
    const step = await openStep2();
    const { grip, toggle, plot } = step;
    expect(toggle).toHaveAttribute("aria-controls", plot.id);
    expect(plot.id).not.toBe("");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.keyDown(grip, { key: "End" });
    expectHeight(step, 300);

    toggle.focus();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("slider", { name: "Chart height" })).toBeNull();
    expect(rulesOf(grip)[PHONE]?.display).toBe("none");
    expect(screen.getByRole("button", { name: "Toggle chart height" })).toBe(
      toggle,
    );
    expect(document.activeElement).toBe(toggle);

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expectHeight(step, 200);
    expect(document.activeElement).toBe(toggle);
    expectControlsInStrip(step);
  }, 90000);

  it("gives both controls whole, separate 44px targets", async () => {
    const { grip, toggle } = await openStep2();
    for (const control of [grip, toggle]) {
      const rules = { ...rulesOf(control).base, ...rulesOf(control)[PHONE] };
      expect(rules.width).toBe("44px");
      expect(rules.height).toBe("44px");
      expect(rules.position).toBe("static");
    }
    expect(rulesOf(grip.parentElement).base.gap).toBe("8px");
  }, 90000);
});

describe("OME-146 L-30 desktop wizard chart guard", () => {
  it("keeps the desktop chart controls on the plot as today at 1440", async () => {
    renderDrawer({ width: 1440, height: 900 });
    fireEvent.click(await screen.findByRole("button", { name: "Next" }, LOAD));
    await screen.findByRole("button", { name: "Create Alert" }, LOAD);
    const toggle = await screen.findByRole(
      "button",
      { name: "Toggle chart height" },
      LOAD,
    );
    const wrapper = toggle.closest(".alert-chart-wrapper");
    expect(wrapper).not.toBeNull();
    expect(rulesOf(wrapper).base.height).toBe("300px");
    expect(rulesOf(toggle).base.position).toBe("absolute");
    expect(toggle).not.toHaveAttribute("aria-controls");
    expect(screen.queryByRole("slider")).toBeNull();
    expect(document.querySelector("[data-alert-chart-strip]")).toBeNull();
  }, 90000);
});
