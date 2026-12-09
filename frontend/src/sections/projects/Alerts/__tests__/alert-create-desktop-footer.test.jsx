import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import axios from "src/utils/axios";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

// The Create alert drawer on a desktop: the actions stay on screen in a
// footer below the step, without scrolling to the end of the long form, and
// the footer is outside the box that scrolls, so it can never cover a field
// reached with the keyboard (WCAG 2.4.11).

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../components/AlertsChart", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: () => null,
}));

const LOAD = { timeout: 60000 };
const FOCUSABLE =
  'input:not([type="hidden"]):not([disabled]), textarea, [role="combobox"], [tabindex="0"]';

let queryClient;

const renderDrawer = (state = {}) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: false,
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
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

// The paper does not scroll. The step scrolls in its own box, and the
// footer with the actions is the next in-flow slot after it, never inside it
// and never laid over it.
const expectFooterOutsideScroll = (action) => {
  const paper = action.closest(".MuiDrawer-paper");
  expect(rulesOf(paper).base.overflow).toBe("hidden");
  const scrollport = paper.querySelector("[data-alert-step-scrollport]");
  expect(scrollport, "The step must scroll in its own box").not.toBeNull();
  expect(rulesOf(scrollport).base["overflow-y"] ?? "").toMatch(/auto|scroll/);
  expect(rulesOf(scrollport).base["min-height"]).toBe("0");
  const footer = action.closest("footer");
  expect(footer, "The actions must be in the drawer footer").not.toBeNull();
  expect(scrollport).not.toContainElement(footer);
  expect(footer.previousElementSibling).toBe(scrollport);
  const rules = rulesOf(footer).base;
  expect(rules["flex-shrink"]).toBe("0");
  expect(["sticky", "fixed", "absolute"]).not.toContain(rules.position);
  expect(footer).toContainElement(
    screen.getByRole("button", { name: "Cancel" }),
  );
  return { scrollport, footer };
};

beforeEach(() => {
  resetAlertStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: [] } });
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  resetAlertStoreState();
  window.matchMedia.mockReset();
  vi.restoreAllMocks();
});

describe("Create alert drawer actions at 1440 wide", () => {
  it("keeps Next and Cancel in a footer outside the scrolling type step", async () => {
    renderDrawer();
    expectFooterOutsideScroll(await findAction("Next"));
  }, 60000);

  it("keeps Create Alert in a footer outside the scrolling form, still submitting the form", async () => {
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    const submit = await findAction("Create Alert");
    const { scrollport, footer } = expectFooterOutsideScroll(submit);
    const name = screen.getByRole("textbox", { name: /Name/ });
    expect(submit.form).toBe(name.closest("form"));
    // Every form field scrolls in the step box, so focus never lands under
    // the footer.
    const fields = [...name.closest("form").querySelectorAll(FOCUSABLE)];
    expect(fields.length).toBeGreaterThan(0);
    fields.forEach((field) => {
      expect(scrollport).toContainElement(field);
      expect(footer).not.toContainElement(field);
    });
  }, 60000);

  it("keeps Update Alert in a footer outside the scrolling form when editing", async () => {
    renderDrawer({ openSheetView: "alert-1" });
    expectFooterOutsideScroll(await findAction("Update Alert"));
  }, 60000);
});
