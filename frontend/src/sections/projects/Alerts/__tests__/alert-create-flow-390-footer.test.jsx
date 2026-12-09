import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import axios, { endpoints } from "src/utils/axios";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("../components/AlertTypeSelector", () => ({ default: () => null }));
vi.mock("../components/AlertsChart", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

let queryClient;

const renderDrawer = (width = 390, state = {}) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: width < 600 && /max-width:\s*599\.95px/.test(query),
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

const findAction = (name) =>
  screen.findByRole("button", { name }, { timeout: 30000 });

const EMAILS_HELP = "Separate emails by commas. can add upto 5 emails";

const PHONE = "@media(max-width:599.95px)";

// The phone paper does not scroll: its four in-flow slots are the header with
// the step tabs, the chart controls strip, the step scrollport and the
// footer. The footer is the last slot, outside the scrollport, and keeps the
// safe area below the actions.
const expectStepFooter = (action) => {
  const paper = action.closest(".MuiDrawer-paper");
  const footer = action.closest("footer");
  expect(footer, "The actions must be in the drawer footer").not.toBeNull();
  const slots = paper.firstElementChild;
  expect(footer).toBe(slots.lastElementChild);
  const scrollport = paper.querySelector("[data-alert-step-scrollport]");
  expect(scrollport, "The step must scroll in its own box").not.toBeNull();
  expect(footer.previousElementSibling).toBe(scrollport);
  expect(scrollport).not.toContainElement(footer);
  // The paper does not scroll at any width; the phone adds its own height
  // and gutters.
  expect({ ...rulesOf(paper).base, ...rulesOf(paper)[PHONE] }).toMatchObject({
    height: "100dvh",
    overflow: "hidden",
    "padding-left": "16px",
    "padding-right": "16px",
  });
  const rules = rulesOf(footer).base;
  expect(rules.position).toBeUndefined();
  expect(rules["flex-shrink"]).toBe("0");
  expect(rules["border-top"]).toBe("1px solid");
  expect(rules["padding-bottom"]).toContain("env(safe-area-inset-bottom");
  expect(footer).toContainElement(
    screen.getByRole("button", { name: "Cancel" }),
  );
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

describe("Alert creation drawer at phone width", () => {
  it("shows the completed project choice as its own step", async () => {
    renderDrawer();
    await findAction("Next");
    expect(
      screen.queryByRole("heading", { name: "Choose a project" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Completed")).toBeInTheDocument();
  });

  it("omits the project step when opened from a project", async () => {
    renderDrawer(390, { mainPage: false });
    await findAction("Next");
    expect(
      screen.queryByRole("heading", { name: "Choose a project" }),
    ).not.toBeInTheDocument();
  });

  it("keeps Next and Cancel in the in-flow footer below the type step", async () => {
    renderDrawer();
    expectStepFooter(await findAction("Next"));
  });

  it("keeps Create Alert in the in-flow footer and associated with the form", async () => {
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    const submit = await findAction("Create Alert");
    expectStepFooter(submit);
    expect(submit.form).toBe(
      screen.getByRole("textbox", { name: /Name/ }).closest("form"),
    );
  });

  it("keeps Update Alert in the in-flow footer when editing", async () => {
    renderDrawer(390, { openSheetView: "alert-1" });
    expectStepFooter(await findAction("Update Alert"));
  });
});

// The desktop drawer keeps its actions in the same footer outside the step
// scrollport (see alert-create-desktop-footer.test.jsx), so they are on
// screen without scrolling the long form and never cover a focused field.
it("keeps the type and form actions in the drawer footer on desktop", async () => {
  renderDrawer(1440);
  const next = await findAction("Next");
  expect(
    screen.queryByRole("heading", { name: "Choose a project" }),
  ).not.toBeInTheDocument();
  const scrollport = document.querySelector("[data-alert-step-scrollport]");
  expect(next.closest("footer")).not.toBeNull();
  expect(scrollport).not.toContainElement(next);
  fireEvent.click(next);
  const submit = await findAction("Create Alert");
  expect(submit.closest("footer")).not.toBeNull();
  expect(scrollport).not.toContainElement(submit);
  expect(submit.form).toBe(
    screen.getByRole("textbox", { name: /Name/ }).closest("form"),
  );
});

describe("Alert configuration Emails guidance and focus order at 390x600", () => {
  it("shows the whole Emails guidance as wrapping helper text below the field", async () => {
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    await findAction("Create Alert");
    fireEvent.click(screen.getByRole("radio", { name: "Email" }));
    const help = await screen.findByText(EMAILS_HELP);
    expect(help).toHaveClass("MuiFormHelperText-root");
    const input = document.querySelector('input[name="notification.emails"]');
    expect(input).not.toBeNull();
    // The same words, not a placeholder cut at the field's edge.
    expect(input.getAttribute("placeholder") ?? "").toBe("");
    expect(
      input.compareDocumentPosition(help) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  }, 60000);

  it("keeps the Emails guidance as the placeholder on desktop", async () => {
    renderDrawer(1440);
    fireEvent.click(await findAction("Next"));
    await findAction("Create Alert");
    fireEvent.click(screen.getByRole("radio", { name: "Email" }));
    const input = await waitFor(() => {
      const found = document.querySelector('input[name="notification.emails"]');
      expect(found).not.toBeNull();
      return found;
    });
    expect(input.getAttribute("placeholder")).toBe(
      "Separate emails by commas. can add upto 5  emails",
    );
    expect(screen.queryByText(EMAILS_HELP)).toBeNull();
  }, 60000);

  it("reaches every step stop and both footer actions with Tab and Shift+Tab, then Create succeeds", async () => {
    const user = userEvent.setup();
    renderDrawer();
    fireEvent.click(await findAction("Next"));
    const submit = await findAction("Create Alert");
    fireEvent.click(screen.getByRole("radio", { name: "Email" }));
    await screen.findByText(EMAILS_HELP);
    const scrollport = document.querySelector("[data-alert-step-scrollport]");
    expect(scrollport).not.toBeNull();
    const footer = submit.closest("footer");
    const cancel = screen.getByRole("button", { name: "Cancel" });

    // Forward from the step landmark: every stop in the step, then the
    // footer's Cancel and Create Alert.
    scrollport.focus();
    const forward = [];
    for (let press = 0; press < 200; press += 1) {
      await user.tab();
      const active = document.activeElement;
      if (footer.contains(active)) break;
      if (!scrollport.contains(active) || forward.includes(active)) break;
      forward.push(active);
    }
    expect(document.activeElement).toBe(cancel);
    await user.tab();
    expect(document.activeElement).toBe(submit);
    expect(forward.length).toBeGreaterThanOrEqual(10);
    expect(forward).toContain(
      document.querySelector('input[name="notification.emails"]'),
    );

    // Backward from Create Alert: the same stops in reverse.
    await user.tab({ shift: true });
    expect(document.activeElement).toBe(cancel);
    const backward = [];
    for (let press = 0; press < 200; press += 1) {
      await user.tab({ shift: true });
      const active = document.activeElement;
      if (!scrollport.contains(active) || active === scrollport) break;
      if (backward.includes(active)) break;
      backward.push(active);
    }
    expect(backward).toEqual([...forward].reverse());

    // The real form still submits from the footer.
    fireEvent.change(document.querySelector('[data-alert-field="name"]'), {
      target: { value: "Slow replies" },
    });
    fireEvent.click(screen.getByRole("radio", { name: "Dynatrace" }));
    fireEvent.change(
      await screen.findByLabelText(/Dynatrace environment URL/),
      { target: { value: "https://tenant.example.test" } },
    );
    fireEvent.change(screen.getByLabelText(/Dynatrace API token/), {
      target: { value: "test-only-token" },
    });
    fireEvent.click(submit);
    await waitFor(
      () =>
        expect(axios.post).toHaveBeenCalledWith(
          expect.stringContaining(endpoints.project.createMonitor),
          expect.anything(),
        ),
      { timeout: 10000 },
    );
  }, 90000);
});
