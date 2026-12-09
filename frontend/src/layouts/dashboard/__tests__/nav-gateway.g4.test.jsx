import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, useLocation } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { resetHostPathForTests } from "src/sections/omega/shell/products";

import NavVertical from "../nav-vertical";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      id: "u1",
      role: "Owner",
      organization_role: "Owner",
      getStartedCompleted: true,
      ws_enabled: false,
    },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: true,
    isCloud: false,
    isEE: false,
    isLoading: false,
  }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({
    data: { features: {} },
    isLoading: false,
    isError: false,
  }),
  useFeatureAllowed: () => ({
    allowed: false,
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [] }),
  useWorkspaceFromList: () => ({ workspace: null }),
}));
vi.mock("src/utils/Mixpanel", () => {
  const names = new Proxy({}, { get: (_, key) => String(key) });
  return { trackEvent: () => {}, Events: names, PropertyName: names };
});
vi.mock("src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher", () => ({
  default: () => <div data-testid="workspace-switcher" />,
}));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: "vertical", onUpdate: () => {} }),
}));

// Central billing asks the gateway's credit ledger; these tests are about the
// rail, so the answer is "no" and no request is made.
vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({ visible: false, isLoading: false }),
}));

// Neither optional read has answered. Every sidebar variant must still let
// the user reach core pages, without advertising capability-specific offers.
vi.mock("src/sections/gateway/models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("src/sections/gateway/mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: undefined, isLoading: true, isPending: true }),
}));

function LocationProbe({ into }) {
  into.pathname = useLocation().pathname;
  return null;
}
LocationProbe.propTypes = { into: PropTypes.object.isRequired };

function renderNav(Nav, path, props = {}) {
  const location = { pathname: null };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter initialEntries={[path]}>
          <Nav openNav={false} onCloseNav={() => {}} {...props} />
          <LocationProbe into={location} />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return location;
}

beforeAll(() => {
  window.matchMedia = (query) => ({
    matches: /min-width/.test(query),
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  });
});
afterEach(() => resetHostPathForTests());

describe("gateway sidebar head (shell contract G-4 section 1)", () => {
  it("has no separate Back to Future AGI row", () => {
    renderNav(NavVertical, "/dashboard/gateway/logs");
    expect(
      screen.queryByRole("button", { name: "Back to Future AGI" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Back to Future AGI")).not.toBeInTheDocument();
  });

  it("returns to Future AGI from the Future AGI entry of the product menu", async () => {
    const location = renderNav(NavVertical, "/dashboard/gateway/logs");
    await userEvent.click(
      screen.getByRole("button", { name: /Switch product/ }),
    );
    const menu = screen.getByRole("menu", { name: "Products" });
    await userEvent.click(
      within(menu).getByRole("menuitem", { name: /Future AGI/ }),
    );
    expect(location.pathname).toBe("/dashboard/develop");
  });

  it("orders product switcher, then workspace switcher in the head", () => {
    renderNav(NavVertical, "/dashboard/gateway/logs");
    const product = screen.getByTestId("omega-product-switcher");
    const workspace = screen.getByTestId("workspace-switcher");
    expect(
      product.compareDocumentPosition(workspace) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});
