import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import AlertsSection from "./AlertsSection";
import { faTestTheme } from "../__tests__/faTheme";

vi.mock("ag-grid-react", () => import("../logs/__tests__/fakeAgGrid"));

const state = vi.hoisted(() => ({ mutate: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", isLoading: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useTestAlertChannel: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateAlertChannel: () => ({
    mutate: vi.fn(),
    isPending: false,
    isError: false,
    error: null,
  }),
  useGatewayConfig: () => ({
    data: {
      alerting: {
        enabled: true,
        rules: [
          {
            name: "High errors",
            metric: "error_rate",
            threshold: 5,
            channels: ["ops"],
            enabled: true,
          },
        ],
        channels: [{ name: "ops", type: "log", enabled: true }],
      },
    },
    isLoading: false,
    error: null,
  }),
  useUpdateConfig: () => ({ mutate: state.mutate, isPending: false }),
}));

const original = window.matchMedia;
const media = (narrow) =>
  vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
const view = (tab) =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={faTestTheme("light")}>
        <MemoryRouter>
          <AlertsSection tab={tab} />
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );

beforeEach(() => {
  window.matchMedia = media(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Alerts at 390 px", () => {
  it("stacks rules as cards with a row menu instead of a grid", async () => {
    const user = userEvent.setup();
    view("rules");
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const card = screen.getByTestId("stacked-row-card");
    expect(within(card).getByText("High errors")).toBeInTheDocument();
    await user.click(
      within(card).getByRole("button", { name: "Actions for High errors" }),
    );
    for (const name of ["Edit", "Pause", "Delete"]) {
      expect(screen.getByRole("menuitem", { name })).toBeInTheDocument();
    }
  });

  it("stacks channels as cards with a Delete menu, and Delete opens a confirm with an X", async () => {
    const user = userEvent.setup();
    view("channels");
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const card = screen.getByTestId("stacked-row-card");
    await user.click(
      within(card).getByRole("button", { name: "Actions for ops" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Delete channel" }),
    ).toBeInTheDocument();
  });

  it("keeps the grid on a wide screen", () => {
    window.matchMedia = media(false);
    view("rules");
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
  });
});
