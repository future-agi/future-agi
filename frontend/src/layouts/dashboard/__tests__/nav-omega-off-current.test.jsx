import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { resetGatewayProbe } from "src/sections/omega/shell/gatewayProbe";
import {
  ShellTestProviders,
  ensureWebStorage,
  installViewport,
} from "src/sections/omega/shell/__tests__/test-providers";

import NavVertical from "../nav-vertical";
import NavMini from "../nav-mini";

// With the Omega switch off, /dashboard/sandboxes (and the other Agent
// infrastructure paths) show the not-enabled page inside the app shell. The
// sidebar marks that page as the current one, as it does on every other page.

vi.mock("src/auth/guard", () => ({
  AuthGuard: ({ children }) => children,
}));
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
    isOSS: false,
    isCloud: true,
    isEE: false,
    isLoading: false,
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

const AGENT_INFRASTRUCTURE = "Agent infrastructure";

function renderNav(Nav, path) {
  render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[path]}>
        <Nav openNav={false} onCloseNav={() => {}} />
      </MemoryRouter>
    </ShellTestProviders>,
  );
}

function mainNav() {
  return screen.getByRole("navigation", { name: "Main navigation" });
}

describe("the sidebar on a switched-off Agent infrastructure page", () => {
  beforeEach(() => {
    resetGatewayProbe();
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    ensureWebStorage();
    installViewport(1280);
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    resetGatewayProbe();
  });

  it.each([
    ["/dashboard/sandboxes", "Sandboxes", "/dashboard/sandboxes"],
    ["/dashboard/sandboxes/sbx_1/files", "Sandboxes", "/dashboard/sandboxes"],
    ["/dashboard/deployments", "Deployments", "/dashboard/deployments"],
  ])("marks the row of %s as the current page", (path, title, href) => {
    renderNav(NavVertical, path);
    const nav = mainNav();
    expect(within(nav).getByText(AGENT_INFRASTRUCTURE)).toBeInTheDocument();
    const current = nav.querySelectorAll('[aria-current="page"]');
    expect(current).toHaveLength(1);
    expect(current[0]).toHaveAttribute("href", href);
    expect(current[0]).toHaveTextContent(title);
    // Only the page the user is on: the products that are off stay out.
    for (const other of ["Studio", "Deployments", "Sandboxes", "Hub"]) {
      if (other === title) continue;
      expect(
        within(nav).queryByRole("link", { name: other, exact: true }),
      ).toBeNull();
    }
  });

  it("marks the current row in the collapsed sidebar too", () => {
    renderNav(NavMini, "/dashboard/sandboxes");
    const link = document.querySelector('a[href="/dashboard/sandboxes"]');
    expect(link).not.toBeNull();
    expect(link).toHaveAttribute("aria-current", "page");
  });

  it("adds no Agent infrastructure row on other pages", () => {
    renderNav(NavVertical, "/dashboard/develop");
    const nav = mainNav();
    expect(within(nav).getByText("Datasets")).toBeInTheDocument();
    expect(within(nav).queryByText(AGENT_INFRASTRUCTURE)).toBeNull();
    expect(document.querySelector('a[href="/dashboard/sandboxes"]')).toBeNull();
  });
});
