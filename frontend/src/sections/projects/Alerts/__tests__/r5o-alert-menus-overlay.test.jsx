import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import SelectProject from "src/sections/alerts/component/SelectProject";
import CreateAlertsDrawer from "../components/CreateAlertsDrawer";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("../components/AlertsChart", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/LLMTracing/common", async (importOriginal) => ({
  ...(await importOriginal()),
  useProjectList: () => ({
    data: [
      { id: "project-1", name: "Support Bot" },
      { id: "project-2", name: "Search Assistant" },
    ],
    isLoading: false,
  }),
}));

let queryClient;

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

function renderAt(width, element) {
  window.matchMedia.mockImplementation((media) => ({
    matches: width < 600 && /max-width:\s*599\.95px/.test(media),
    media,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>{element}</QueryClientProvider>,
  );
}

async function openConfiguration(user) {
  useAlertStore.setState({
    mainPage: true,
    selectedProject: "project-1",
    alertType: "count_of_errors",
  });
  renderAt(390, <CreateAlertsDrawer open />);
  await user.click(
    await screen.findByRole("button", { name: "Next" }, { timeout: 30000 }),
  );
  await screen.findByRole(
    "button",
    { name: "Create Alert" },
    { timeout: 30000 },
  );
}

it("overlays both phone Threshold menus and dismisses them without a focus trap", async () => {
  const user = userEvent.setup();
  await openConfiguration(user);

  for (const level of ["critical", "warning"]) {
    const threshold = document.querySelector(
      `[data-alert-field="${level}-threshold-operator"]`,
    );
    const assertOverlay = async () => {
      const menu = screen.getByRole("menu", { name: "Threshold" });
      expect(menu).toContainElement(
        screen.getByRole("menuitem", { name: "Above" }),
      );
      expect(menu).toContainElement(
        screen.getByRole("menuitem", { name: "Below" }),
      );
      const overlay = menu.closest("[data-alert-select-menu]");
      expect(overlay.closest(".MuiDrawer-paper")).not.toBeNull();
      await waitFor(() =>
        expect(getComputedStyle(overlay).position).toMatch(/absolute|fixed/),
      );
    };
    await user.click(threshold);
    await assertOverlay();
    await user.keyboard("{Escape}");
    expect(threshold).toHaveFocus();
    expect(
      screen.queryByRole("menu", { name: "Threshold" }),
    ).not.toBeInTheDocument();

    await user.click(threshold);
    await user.keyboard("{ArrowDown}");
    expect(screen.getByRole("menuitem", { name: "Above" })).toHaveFocus();
    await user.tab();
    expect(
      screen.queryByRole("menu", { name: "Threshold" }),
    ).not.toBeInTheDocument();
    expect(
      document.querySelector(`[data-alert-field="${level}-threshold-value"]`),
    ).toHaveFocus();
  }
}, 90000);

it("reveals the whole Emails field on Tab without moving it on a click", async () => {
  const user = userEvent.setup();
  await openConfiguration(user);
  const emails = screen.getByRole("textbox", { name: "Emails" });
  const revealBox = vi.fn();
  emails.parentElement.scrollIntoView = revealBox;

  await user.click(emails);
  await new Promise((resolve) => requestAnimationFrame(resolve));
  expect(revealBox).not.toHaveBeenCalled();

  await user.tab({ shift: true });
  expect(
    screen.getByRole("radio", { name: "Email", exact: true }),
  ).toHaveFocus();
  await user.tab();
  expect(emails).toHaveFocus();
  await waitFor(() =>
    expect(revealBox).toHaveBeenCalledWith({ block: "nearest" }),
  );
}, 90000);

function openProject() {
  const onClose = vi.fn();
  renderAt(
    390,
    <SelectProject
      open
      value="project-1"
      onChange={vi.fn()}
      onClose={onClose}
      onAction={vi.fn()}
    />,
  );
  return {
    onClose,
    project: screen.getByRole("combobox", { name: "Project" }),
  };
}

it("overlays Project results inside its dialog", async () => {
  const user = userEvent.setup();
  const { project } = openProject();
  await user.click(project);
  const listbox = screen.getByRole("listbox");
  const overlay = listbox.closest(".MuiAutocomplete-popper");
  expect(overlay.closest(".MuiDialog-paper")).not.toBeNull();
  await waitFor(() =>
    expect(getComputedStyle(overlay).position).toMatch(/absolute|fixed/),
  );
});

it.each(["Escape", "Tab", "Shift+Tab"])(
  "%s dismisses the empty Project results without closing the dialog",
  async (key) => {
    const user = userEvent.setup();
    const { onClose, project } = openProject();
    await user.click(project);
    await user.keyboard("nomatch");
    expect(screen.getByText("No option found")).toBeVisible();
    if (key === "Escape") {
      await user.keyboard("{Escape}");
      expect(project).toHaveFocus();
    } else {
      await user.tab({ shift: key === "Shift+Tab" });
      expect(project).not.toHaveFocus();
    }
    expect(screen.queryByText("No option found")).not.toBeInTheDocument();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  },
);
