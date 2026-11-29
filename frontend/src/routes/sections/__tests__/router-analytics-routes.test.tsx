import type { ReactNode } from "react";
import { render, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { getAnalyticsRoutes } from "src/utils/analyticsRouteRegistry";
import { projectPageAddress } from "src/utils/posthog-page-address";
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
});
