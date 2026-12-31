import { Suspense } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import {
  MemoryRouter,
  Navigate,
  Route,
  Routes,
  matchRoutes,
} from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import RoleProtection from "../../components/role-protection";
import WorkspaceRoleProtection from "../../components/workspace-role-protection";
import { dashboardRoutes } from "../dashboard";

// The real page needs the provider-status and custom-model APIs; its cards
// have their own tests (AIProviders.cards.test.jsx). Here it only has to be
// the page a settings route loads.
vi.mock("src/pages/dashboard/settings/AIProviders", () => ({
  default: () => "Settings AI Providers page",
}));
// A workspace's page shows it for the current workspace only
// (WorkspaceAIProviders.scope.test.jsx).
vi.mock("src/contexts/WorkspaceContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspace: () => ({ currentWorkspaceId: "ws-1", isReady: true }),
}));

const CATCH_ALL = { path: "*" };
const GATEWAY_PROVIDERS = "/dashboard/gateway/providers";
const ORG_URL = "/dashboard/settings/ai-providers";
const WORKSPACE_URL = "/dashboard/settings/workspace/ws-1/ai-providers";

// A user with workspaces; `null` (no user loaded yet) also registers them.
const WS_USER = { organization_role: "Owner", ws_enabled: true };

function matchesFor(user, url) {
  const routes = [...dashboardRoutes(user, null, { isCloud: true }), CATCH_ALL];
  return matchRoutes(routes, url) ?? [];
}

function leafRoute(user, url) {
  return matchesFor(user, url).at(-1)?.route;
}

afterEach(cleanup);

describe("Settings > AI Providers routes", () => {
  it.each([
    [null, ORG_URL, ["dashboard", "settings", "ai-providers"]],
    [WS_USER, ORG_URL, ["dashboard", "settings", "ai-providers"]],
    [
      null,
      WORKSPACE_URL,
      ["dashboard", "settings", "workspace", ":workspaceId", "ai-providers"],
    ],
    [
      WS_USER,
      WORKSPACE_URL,
      ["dashboard", "settings", "workspace", ":workspaceId", "ai-providers"],
    ],
  ])("user %j: %s matches its own settings route", (user, url, chain) => {
    expect(matchesFor(user, url).map((match) => match.route.path)).toEqual(
      chain,
    );
  });

  it.each([
    [ORG_URL, RoleProtection],
    [WORKSPACE_URL, WorkspaceRoleProtection],
  ])(
    "%s renders a protected page, not a redirect to Gateway > Providers",
    (url, Protection) => {
      const route = leafRoute(WS_USER, url);
      expect(route).not.toBe(CATCH_ALL);
      expect(route.element.type).not.toBe(Navigate);
      expect(route.element.type).toBe(Protection);
      const page = route.element.props.children;
      expect(page.type).not.toBe(Navigate);
      expect(page.props?.to).not.toBe(GATEWAY_PROVIDERS);
    },
  );

  it.each([ORG_URL, WORKSPACE_URL])(
    "%s loads the Settings AI Providers page",
    async (url) => {
      const page = leafRoute(WS_USER, url).element.props.children;
      render(
        <HelmetProvider>
          <MemoryRouter initialEntries={[url]}>
            <Suspense fallback={<div>Loading page</div>}>
              <Routes>
                <Route path={ORG_URL} element={page} />
                <Route
                  path="/dashboard/settings/workspace/:workspaceId/ai-providers"
                  element={page}
                />
              </Routes>
            </Suspense>
          </MemoryRouter>
        </HelmetProvider>,
      );
      expect(
        await screen.findByText("Settings AI Providers page"),
      ).toBeInTheDocument();
    },
  );
});
