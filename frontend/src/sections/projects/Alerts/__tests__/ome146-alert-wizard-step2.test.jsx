import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import axios from "src/utils/axios";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

// OME-146 L-27: Step 2 of the Create Alerts wizard on a short phone. The
// paper never scrolls; the step scrolls in its own box between the header
// (with the chart controls strip) and the footer. Every entry to Step 2,
// including a return from a scrolled Step 1, starts that box at the top and
// focuses the step landmark without scrolling. The real date presets and
// form are rendered; only the Apex plot is replaced, as jsdom can't draw it.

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

let queryClient;

const renderDrawer = ({ width = 390, height = 600, state = {} } = {}) => {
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
    ...state,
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

const findAction = (name) => screen.findByRole("button", { name }, LOAD);
const stepPort = (name) => screen.getByRole("region", { name });
const FOCUSABLE =
  'input:not([type="hidden"]):not([disabled]), button:not([disabled]), textarea, a[href], [tabindex]:not([tabindex="-1"])';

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

describe("OME-146 L-27 alert wizard Step 2 entry at 390x600", () => {
  it("titles the drawer Create alert, the name the list gives the action", async () => {
    renderDrawer();
    expect(await screen.findByText("Create alert", {}, LOAD)).toBeVisible();
    expect(screen.queryByText("Create Alerts")).toBeNull();
  });

  it("lays the phone paper out as four in-flow slots with only the step scrolling", async () => {
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    const submit = await findAction("Create Alert");
    const port = stepPort("Set Alert Configuration");
    const paper = port.closest(".MuiDrawer-paper");

    expect({ ...rulesOf(paper).base, ...rulesOf(paper)[PHONE] }).toMatchObject({
      height: "100dvh",
      "max-height": "100dvh",
      overflow: "hidden",
      "padding-left": "16px",
      "padding-right": "16px",
    });
    const slots = [...paper.firstElementChild.children];
    const header = slots[0];
    expect(header).toContainElement(
      screen.getByRole("button", { name: /Set Alert Configuration/ }),
    );
    expect(rulesOf(header)[PHONE]?.position).toBe("static");
    const strip = paper.querySelector("[data-alert-chart-strip]");
    expect(slots).toEqual([header, strip, port, submit.closest("footer")]);
    expect(rulesOf(port).base).toMatchObject({
      flex: "1",
      "min-height": "0",
      "min-width": "0",
      "overflow-y": "auto",
      "scroll-padding-top": "8px",
      "scroll-padding-bottom": "8px",
    });

    // The real date presets start the step, so none sits under the header.
    const stops = [...port.querySelectorAll(FOCUSABLE)];
    expect(stops[0]).toHaveTextContent("Custom");
    expect(port).toContainElement(screen.getByRole("button", { name: "12M" }));
  }, 60000);

  it("starts Step 2 at the top and focuses its landmark on entry and on re-entry from a scrolled Step 1", async () => {
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    renderDrawer();
    const next = await findAction("Next");
    const typeStep = stepPort("Select Alert Type");
    typeStep.scrollTop = 260;

    fireEvent.click(next);
    await findAction("Create Alert");
    const port = stepPort("Set Alert Configuration");
    // The same scrollport, reset; the paper itself is never scrolled.
    expect(port).toBe(typeStep);
    expect(port.scrollTop).toBe(0);
    expect(port.closest(".MuiDrawer-paper").scrollTop).toBe(0);
    expect(document.activeElement).toBe(port);
    expect(focus.mock.contexts).toContain(port);
    const call = focus.mock.contexts.lastIndexOf(port);
    expect(focus.mock.calls[call][0]).toEqual({ preventScroll: true });

    // Back to Step 1, scroll it, and come back with the step control.
    fireEvent.click(screen.getByRole("button", { name: /Select Alert Type/ }));
    await findAction("Next");
    stepPort("Select Alert Type").scrollTop = 310;
    fireEvent.click(
      screen.getByRole("button", { name: /Set Alert Configuration/ }),
    );
    await findAction("Create Alert");
    expect(stepPort("Set Alert Configuration").scrollTop).toBe(0);
    expect(document.activeElement).toBe(stepPort("Set Alert Configuration"));
  }, 60000);

  it("starts an alert being edited at the top of Step 2 with its landmark focused", async () => {
    renderDrawer({ state: { openSheetView: "alert-1" } });
    await findAction("Update Alert");
    const port = stepPort("Set Alert Configuration");
    expect(port.scrollTop).toBe(0);
    expect(document.activeElement).toBe(port);
  }, 60000);

  it("keeps the Step 2 scroll and focus through form updates and a refresh", async () => {
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    await findAction("Create Alert");
    const port = stepPort("Set Alert Configuration");
    port.scrollTop = 140;

    const name = document.querySelector('[data-alert-field="name"]');
    name.focus();
    fireEvent.change(name, { target: { value: "Slow replies" } });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(port.scrollTop).toBe(140);
    expect(document.activeElement).toBe(name);

    const refresh = screen.getByRole("button", { name: "Refresh" });
    refresh.focus();
    fireEvent.click(refresh);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(port.scrollTop).toBe(140);
    expect(document.activeElement).toBe(refresh);
  }, 60000);

  it("gives every wrapped phone date preset a whole 44px target", async () => {
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    await findAction("Create Alert");
    const group = screen
      .getByRole("button", { name: "12M" })
      .closest(".MuiButtonGroup-root");
    // The strip's own nested rule for the grouped buttons.
    const css = [...document.querySelectorAll("style")]
      .map((tag) => tag.textContent)
      .join("\n")
      .replace(/\s+/g, "");
    const strips = [];
    for (let el = group.parentElement; el; el = el.parentElement) {
      [...el.classList]
        .filter((c) => c.startsWith("css-"))
        .forEach((c) => strips.push(c));
    }
    const nested = strips.some((cls) =>
      new RegExp(
        `\\.${cls}\\.${cls}\\.MuiButtonGroup-root>\\.MuiButtonGroup-grouped\\{[^}]*min-height:44px`,
      ).test(css),
    );
    expect(nested, "12M and every other preset are 44px tall").toBe(true);
  }, 60000);
});

describe("OME-146 L-27 desktop wizard guard", () => {
  // The desktop paper does not scroll either: the step scrolls in its own
  // box and the actions sit in the footer below it, so they are on screen
  // without scrolling the long form and never cover a focused field. The
  // chart controls stay in the plot on desktop.
  it("keeps the header, step scrollport and footer actions, without the chart strip, at 1440", async () => {
    renderDrawer({ width: 1440, height: 900 });
    fireEvent.click(await findAction("Next"));
    const submit = await findAction("Create Alert");
    const port = stepPort("Set Alert Configuration");
    expect(document.querySelector("[data-alert-chart-strip]")).toBeNull();
    const paper = submit.closest(".MuiDrawer-paper");
    expect(rulesOf(paper).base.overflow).toBe("hidden");
    const slots = [...paper.firstElementChild.children];
    expect(slots).toEqual([slots[0], port, submit.closest("footer")]);
    expect(rulesOf(port).base["overflow-y"]).toBe("auto");
  }, 60000);
});
