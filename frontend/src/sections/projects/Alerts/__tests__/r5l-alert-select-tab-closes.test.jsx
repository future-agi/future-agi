import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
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

let queryClient;

beforeEach(() => {
  window.matchMedia.mockImplementation((media) => ({
    matches: /max-width:\s*599\.95px/.test(media),
    media,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
  resetAlertStoreState();
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: [] } });
});

afterEach(() => {
  cleanup();
  queryClient?.clear();
  resetAlertStoreState();
  vi.restoreAllMocks();
});

async function openConfiguration(user) {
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
  await user.click(
    await screen.findByRole("button", { name: "Next" }, { timeout: 30000 }),
  );
  await screen.findByRole(
    "button",
    { name: "Create Alert" },
    { timeout: 30000 },
  );
}

it("closes the Interval menu on Tab and Shift+Tab without trapping focus", async () => {
  const user = userEvent.setup();
  await openConfiguration(user);
  const metric = screen.getByLabelText("Metric");
  const interval = screen.getByLabelText("Interval");
  const addFilter = screen.getByRole("button", { name: "Add Filter" });

  await user.click(metric);
  await user.tab();
  expect(interval).toHaveFocus();
  // This choice is unique to Interval, across both menu implementations.
  expect(screen.getByText("5 minute interval")).toBeVisible();
  await user.tab();
  expect(addFilter).toHaveFocus();
  await waitFor(() =>
    expect(screen.queryByText("5 minute interval")).not.toBeInTheDocument(),
  );

  await user.tab({ shift: true });
  expect(interval).toHaveFocus();
  expect(screen.getByText("5 minute interval")).toBeVisible();
  await user.tab({ shift: true });
  expect(metric).toHaveFocus();
  await waitFor(() =>
    expect(screen.queryByText("5 minute interval")).not.toBeInTheDocument(),
  );
}, 90000);

it("selects an interval with the keyboard or pointer and returns to ordinary Tab order", async () => {
  const user = userEvent.setup();
  await openConfiguration(user);
  const metric = screen.getByLabelText("Metric");
  const interval = screen.getByLabelText("Interval");
  const addFilter = screen.getByRole("button", { name: "Add Filter" });

  await user.click(metric);
  await user.tab();
  await user.keyboard("{ArrowDown}{Enter}");
  expect(interval).toHaveFocus();
  expect(interval).toHaveValue("5 minute interval");
  expect(screen.queryByText("10 minute interval")).not.toBeInTheDocument();

  await user.keyboard("{ArrowDown}");
  expect(
    screen.getByRole("menuitem", { name: "5 minute interval" }),
  ).toHaveFocus();
  await user.tab();
  expect(addFilter).toHaveFocus();
  expect(screen.queryByText("10 minute interval")).not.toBeInTheDocument();

  await user.click(interval);
  await user.click(screen.getByText("15 minute interval"));
  expect(interval).toHaveValue("15 minute interval");
  expect(screen.queryByText("10 minute interval")).not.toBeInTheDocument();

  await user.keyboard("{ArrowUp}");
  expect(
    screen.getByRole("menuitem", { name: "4 hour interval" }),
  ).toHaveFocus();
  await user.tab({ shift: true });
  expect(metric).toHaveFocus();
  expect(screen.queryByText("10 minute interval")).not.toBeInTheDocument();
}, 90000);
