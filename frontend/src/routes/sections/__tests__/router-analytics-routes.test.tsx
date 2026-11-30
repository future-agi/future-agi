import type { ReactNode } from "react";
import { render, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, type RouteObject } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import {
  getAnalyticsRoutes,
  setStartupAnalyticsRoutes,
} from "src/utils/analyticsRouteRegistry";
import { projectPageAddress } from "src/utils/posthog-page-address";
import { analyticsStartupRoutes, appRoutes } from "../app-routes";
import { dashboardRoutes } from "../dashboard";
import Router from "../index";

// The real Router with the real route tree: once it has committed, PostHog
// page addresses are reported by the templates of that tree. Only the guards
// and the dashboard layout are stubbed, as in router-restricted.test.jsx.
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  const pass = ({ children }: { children?: ReactNode }) =>
    children ?? <Outlet />;
  return Object.fromEntries(Object.keys(actual).map((name) => [name, pass]));
});
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }: { children?: ReactNode }) => children ?? <Outlet />,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: false,
    isCloud: true,
    isSuccess: true,
    isLoading: false,
  }),
  usePostLoginPath: () => "/dashboard/develop",
}));

const ORIGIN = window.location.origin;

// Every route's full path pattern ("/dashboard/users/:userId").
const patternsOf = (routes: RouteObject[], base = ""): string[] =>
  routes.flatMap((route) => {
    let path = base;
    if (route.path?.startsWith("/")) path = route.path;
    else if (route.path) path = `${base.replace(/\/$/, "")}/${route.path}`;
    const own = route.path || route.index ? [path || "/"] : [];
    return [...own, ...patternsOf(route.children ?? [], path)];
  });

// Users whose trees differ: role-gated settings and keys, workspaces, and the
// Simulate pages some organizations do not have.
const USERS = [
  null,
  { organization_role: "Owner", ws_enabled: true },
  { organization_role: "Admin", ws_enabled: false },
  {
    organization_role: "Member",
    default_workspace_role: "workspace_member",
    restrict_simulate_to_environments: true,
  },
  { organization_role: "Viewer", default_workspace_role: "workspace_admin" },
];

describe("Router route templates for PostHog", () => {
  it("registers its committed routes, so user and trace pages are sent by template", async () => {
    expect(getAnalyticsRoutes()).toBeUndefined();
    expect(
      projectPageAddress(`${ORIGIN}/dashboard/users/cust%40example.test`),
    ).toBe(ORIGIN);

    const { unmount } = render(
      <HelmetProvider>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <Router />
        </MemoryRouter>
      </HelmetProvider>,
    );
    await waitFor(() => expect(getAnalyticsRoutes()).toBeDefined());

    expect(
      projectPageAddress(
        `${ORIGIN}/dashboard/users/${encodeURIComponent(
          "cust.USERMAILQ7@example.test",
        )}?tab=1`,
      ),
    ).toBe(`${ORIGIN}/dashboard/users/:id`);
    expect(
      projectPageAddress(
        `${ORIGIN}/dashboard/observe/synthetic-project/trace/trace-TRACEIDM4?x=1`,
      ),
    ).toBe(`${ORIGIN}/dashboard/observe/:id/trace/:id`);
    expect(projectPageAddress(`${ORIGIN}/dashboard/develop?x=1`)).toBe(
      `${ORIGIN}/dashboard/develop`,
    );

    unmount();
    expect(getAnalyticsRoutes()).toBeUndefined();
  });

  it("starts PostHog with every route the Router can commit, in each deployment mode", () => {
    const startup = new Set(patternsOf(analyticsStartupRoutes()));
    [true, false].forEach((isCloud) => {
      USERS.forEach((user) => {
        const committed = patternsOf(
          appRoutes("/", dashboardRoutes(user, null, { isCloud })),
        );
        expect(committed.length).toBeGreaterThan(100);
        expect(
          committed.filter((pattern) => !startup.has(pattern)),
          `routes missing from the startup tree (isCloud ${isCloud})`,
        ).toEqual([]);
      });
    });
    // The cloud-only and self-hosted-only settings pages are both in it.
    expect([...startup]).toEqual(
      expect.arrayContaining([
        "/dashboard/settings/billing",
        "/dashboard/settings/pricing",
        "/dashboard/settings/ee-licenses",
        "/dashboard/settings/workspace/:workspaceId/general",
        "/dashboard/keys",
        "/*",
      ]),
    );
  });

  it("reports pages by the startup tree before the Router has committed", () => {
    expect(getAnalyticsRoutes()).toBeUndefined();
    const unsetStartup = setStartupAnalyticsRoutes(analyticsStartupRoutes());
    try {
      expect(
        projectPageAddress(
          `${ORIGIN}/dashboard/users/${encodeURIComponent(
            "cust.USERMAILQ7@example.test",
          )}?tab=1`,
        ),
      ).toBe(`${ORIGIN}/dashboard/users/:id`);
      expect(
        projectPageAddress(
          `${ORIGIN}/dashboard/observe/synthetic-project/trace/trace-TRACEIDM4?x=1`,
        ),
      ).toBe(`${ORIGIN}/dashboard/observe/:id/trace/:id`);
      expect(
        projectPageAddress(`${ORIGIN}/dashboard/settings/pricing?upgrade=1`),
      ).toBe(`${ORIGIN}/dashboard/settings/pricing`);
      // An unknown path is sent as the 404 catch-all's template.
      expect(projectPageAddress(`${ORIGIN}/no-such-page/PROJM3`)).toBe(
        `${ORIGIN}/:id`,
      );
    } finally {
      unsetStartup();
    }
    expect(getAnalyticsRoutes()).toBeUndefined();
  });
});
