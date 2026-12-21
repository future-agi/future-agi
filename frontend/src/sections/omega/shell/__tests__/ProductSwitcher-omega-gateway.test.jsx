import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, useLocation } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ProductSwitcher from "../ProductSwitcher";
import { resetHostPathForTests } from "../products";

const capState = vi.hoisted(() => ({
  data: undefined,
  isLoading: true,
  isError: false,
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useCapabilities: () => capState,
}));

function LocationProbe({ into }) {
  into.pathname = useLocation().pathname;
  return null;
}
LocationProbe.propTypes = { into: PropTypes.object.isRequired };

function renderSwitcher(path) {
  const location = { pathname: null };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light"), typography })}>
        <MemoryRouter initialEntries={[path]}>
          <ProductSwitcher />
          <LocationProbe into={location} />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return location;
}

describe("ProductSwitcher fails closed on Omega Console when admission is unknown", () => {
  beforeEach(() => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "1" };
    capState.data = undefined;
    capState.isLoading = true;
    capState.isError = false;
  });

  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
    resetHostPathForTests();
  });

  it.each([
    ["/dashboard/gateway", { data: undefined, isLoading: true, isError: false }],
    ["/dashboard/gateway/providers", { data: undefined, isLoading: false, isError: true }],
    ["/dashboard/develop", { data: { features: {} }, isLoading: false, isError: false }],
  ])("hides Omega Console on %s when admission is unknown (%o)", async (path, state) => {
    Object.assign(capState, state);
    renderSwitcher(path);
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    const menu = screen.getByRole("menu", { name: "Products" });
    const labels = within(menu)
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
    expect(labels).toEqual([
      expect.stringContaining("Future AGI"),
      expect.stringContaining("AI Gateway"),
    ]);
  });

  it("lists Omega Console and navigates cleanly when admitted", async () => {
    Object.assign(capState, {
      data: { features: { omega_console: { allowed: true } } },
      isLoading: false,
      isError: false,
    });
    const location = renderSwitcher("/dashboard/gateway/providers");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByTestId("omega-product-option-omega-console"));
    expect(location.pathname).toBe("/dashboard/console");
  });
});
