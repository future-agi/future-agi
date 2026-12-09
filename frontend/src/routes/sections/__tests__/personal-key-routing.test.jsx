import React from "react";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Navigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dashboardRoutes } from "../dashboard";
import { useNavData } from "src/layouts/dashboard/config-navigation";
import { paths } from "src/routes/paths";

const identity = vi.hoisted(() => ({ user: {}, workspaceRole: null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: identity.user }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: identity.workspaceRole }),
}));
vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProducts: () => ({}),
}));
vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));
vi.mock("src/routes/hooks", () => ({
  usePathname: () => "/dashboard/keys",
  useRouter: () => ({}),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: () => {},
  Events: {},
  PropertyName: {},
}));

afterEach(() => vi.unstubAllEnvs());
const roles = [
  ["Owner", "workspace_admin"],
  ["Admin", "workspace_admin"],
  ["Member", "workspace_member"],
  ["Viewer", "workspace_member"],
  ["Viewer", "workspace_viewer"],
];
describe("personal Keys navigation", () => {
  it.each(roles)(
    "registers the Keys page for %s with %s",
    (organizationRole, workspaceRole) => {
      const [dashboard] = dashboardRoutes(
        { organization_role: organizationRole },
        workspaceRole,
      );
      expect(
        dashboard.children.filter(({ path }) => path === "keys"),
      ).toHaveLength(1);
      expect(
        dashboard.children.find(({ path }) => path === "keys").element,
      ).toBeTruthy();
    },
  );
  it.each(roles)(
    "advertises the same Keys page for %s with %s",
    (organizationRole, workspaceRole) => {
      vi.stubEnv("VITE_OMEGA_CONSOLE", "");
      identity.user = { organization_role: organizationRole };
      identity.workspaceRole = workspaceRole;
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const { result } = renderHook(() => useNavData(), {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      });
      const keys = result.current
        .flatMap(({ items }) => items)
        .filter(({ path }) => path === "/dashboard/keys");
      expect(keys).toHaveLength(1);
      // The Build row is "Keys", as the page it opens is titled; "API keys"
      // names only the Settings row for the same page.
      expect(keys[0].title).toBe("Keys");
    },
  );

  it.each(roles)(
    "redirects /dashboard/settings/keys to /dashboard/keys for %s with %s",
    (organizationRole, workspaceRole) => {
      const [dashboard] = dashboardRoutes(
        { organization_role: organizationRole },
        workspaceRole,
      );
      const appKeys = dashboard.children.find(({ path }) => path === "keys");
      const settings = dashboard.children.find(
        ({ path }) => path === "settings",
      );
      const settingsKeys = settings.children.filter(
        ({ path }) => path === "keys",
      );
      expect(settingsKeys).toHaveLength(1);
      expect(settingsKeys[0].element.type).toBe(Navigate);
      expect(settingsKeys[0].element.props.to).toBe("/dashboard/keys");
      expect(settingsKeys[0].element.props.replace).toBe(true);
      // Build > Keys stays its own page, not a redirect.
      expect(appKeys.element.type).not.toBe(Navigate);
      expect(appKeys.children).toBeUndefined();
    },
  );
  it("redirects the legacy underscore address /dashboard/settings/api_keys to /dashboard/keys", () => {
    const [dashboard] = dashboardRoutes(
      { organization_role: "Admin" },
      "workspace_admin",
    );
    const settings = dashboard.children.find(({ path }) => path === "settings");
    const legacy = settings.children.filter(({ path }) => path === "api_keys");
    expect(legacy).toHaveLength(1);
    expect(legacy[0].element.type).toBe(Navigate);
    expect(legacy[0].element.props.to).toBe("/dashboard/keys");
    expect(legacy[0].element.props.replace).toBe(true);
  });
  it("names the Settings keys address", () => {
    expect(paths.dashboard.settings.keys).toBe("/dashboard/settings/keys");
    expect(paths.dashboard.keys).toBe("/dashboard/keys");
  });
});
