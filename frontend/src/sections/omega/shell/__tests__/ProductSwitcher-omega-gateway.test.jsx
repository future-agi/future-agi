import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, useLocation } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ProductSwitcher from "../ProductSwitcher";
import {
  PRODUCT,
  readLastProduct,
  rememberHostPath,
  resetHostPathForTests,
  writeLastProduct,
} from "../products";
import { capabilitiesAnswer } from "./rollout-answer";
import { ensureWebStorage } from "./test-providers";

const capState = vi.hoisted(() => ({
  data: undefined,
  isLoading: true,
  isError: false,
}));
const accessState = vi.hoisted(() => ({
  orgLevel: 15,
  wsLevel: 8,
  currentWorkspaceId: "ws-1",
  currentWorkspaceRole: null,
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useCapabilities: () => capState,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: accessState.orgLevel }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: accessState.wsLevel,
    currentWorkspaceId: accessState.currentWorkspaceId,
    currentWorkspaceRole: accessState.currentWorkspaceRole,
  }),
}));

function LocationProbe({ into }) {
  into.pathname = useLocation().pathname;
  return null;
}
LocationProbe.propTypes = { into: PropTypes.object.isRequired };

function renderSwitcher(path, user = { id: "user-1" }) {
  const location = { pathname: null };
  render(
    <AuthContext.Provider
      value={{ user, authenticated: Boolean(user), loading: false }}
    >
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light"), typography })}
        >
          <MemoryRouter initialEntries={[path]}>
            <ProductSwitcher />
            <LocationProbe into={location} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return location;
}

describe("ProductSwitcher fails closed on Omega Console when admission is unknown", () => {
  beforeEach(() => {
    ensureWebStorage();
    localStorage.clear();
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "1" };
    capState.data = undefined;
    capState.isLoading = true;
    capState.isError = false;
    accessState.orgLevel = 15;
    accessState.wsLevel = 8;
    accessState.currentWorkspaceRole = null;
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

  it.each([
    { path: "/dashboard/console/chat", flag: "1", last: "/dashboard/observe" },
    { path: "/dashboard/console", flag: "0", last: null },
  ])(
    "returns to Future AGI from $path without Console access",
    async ({ path, flag, last }) => {
      window.__FUTURE_AGI_CONFIG__.VITE_OMEGA_CONSOLE = flag;
      capState.data = capabilitiesAnswer({ admitted: [] });
      capState.isLoading = false;
      if (last) rememberHostPath(last, "user-1");
      writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
      const location = renderSwitcher(path);

      await userEvent.click(
        screen.getByRole("button", {
          name: "Switch product (current: Future AGI)",
        }),
      );
      expect(screen.queryByText("Omega Console")).toBeNull();
      await userEvent.click(
        screen.getByRole("menuitem", { name: /Future AGI/ }),
      );

      expect(location.pathname).toBe(last ?? "/dashboard/develop");
      expect(readLastProduct("user-1")).toBe(PRODUCT.FUTURE_AGI);
    },
  );

  it.each([
    ["/dashboard/observe", /Future AGI/],
    ["/dashboard/gateway/providers", /AI Gateway/],
    ["/dashboard/console/chat", /Omega Console/],
  ])(
    "stays on %s when reselecting the current product",
    async (path, name) => {
      capState.data = capabilitiesAnswer({ admitted: ["console"] });
      capState.isLoading = false;
      const location = renderSwitcher(path);

      await userEvent.click(screen.getByTestId("omega-product-switcher"));
      await userEvent.click(screen.getByRole("menuitem", { name }));

      expect(location.pathname).toBe(path);
      expect(readLastProduct("user-1")).toBeNull();
    },
  );

  it("lists Omega Console and navigates cleanly without prematurely persisting Omega Console on click", async () => {
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    Object.assign(capState, {
      data: { features: { omega_console: { allowed: true } } },
      isLoading: false,
      isError: false,
    });
    const location = renderSwitcher("/dashboard/gateway/providers");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByTestId("omega-product-option-omega-console"));
    expect(location.pathname).toBe("/dashboard/console");
    // Omega Console is persisted only once OmegaConsoleLayout confirms the
    // embedded frame is connected for an allowed user.
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);

    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByRole("menuitem", { name: /Future AGI/ }));
    expect(location.pathname).toBe("/dashboard/develop");
    expect(readLastProduct("user-1")).toBe(PRODUCT.FUTURE_AGI);
  });

  it("remembers AI Gateway and Future AGI on switcher click", async () => {
    Object.assign(capState, {
      data: { features: {} },
      isLoading: false,
      isError: false,
    });
    renderSwitcher("/dashboard/develop");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByTestId("omega-product-option-ai-gateway"));
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);

    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByTestId("omega-product-option-future-agi"));
    expect(readLastProduct("user-1")).toBe(PRODUCT.FUTURE_AGI);
  });

  it("never records Omega Console on click for a Viewer", async () => {
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    Object.assign(capState, {
      data: { features: { omega_console: { allowed: true } } },
      isLoading: false,
      isError: false,
    });
    accessState.orgLevel = 1;
    accessState.wsLevel = 1;
    accessState.currentWorkspaceRole = "workspace_viewer";

    renderSwitcher("/dashboard/gateway");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByTestId("omega-product-option-omega-console"));
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);
  });

  it("never records Omega Console on click when Console is paused", async () => {
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    accessState.orgLevel = 15;
    accessState.wsLevel = 8;
    accessState.currentWorkspaceRole = null;
    Object.assign(capState, {
      data: {
        features: {
          omega_console: { allowed: false, reason_code: "PRODUCT_PAUSED" },
        },
      },
      isLoading: false,
      isError: false,
    });

    renderSwitcher("/dashboard/gateway");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    await userEvent.click(screen.getByTestId("omega-product-option-omega-console"));
    expect(readLastProduct("user-1")).toBe(PRODUCT.AI_GATEWAY);
  });
});
