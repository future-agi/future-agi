import { Suspense } from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { matchRoutes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import RoleProtection from "../../components/role-protection";
import WorkspaceRoleProtection from "../../components/workspace-role-protection";
import { paths } from "../../paths";
import { dashboardRoutes } from "../dashboard";

vi.mock(
  "src/sections/settings/integrations/webhooks/WebhookEndpointPage",
  () => ({
    default: () => "Webhook Endpoint page",
  }),
);

const CATCH_ALL = { path: "*" };
const ORG_URL = paths.dashboard.settings.webhookEndpoint("whep_1");
const WORKSPACE_URL = paths.dashboard.settings.workspaceWebhookEndpoint(
  "ws-1",
  "whep_1",
);

const WS_USER = { organization_role: "Owner", ws_enabled: true };

function matchesFor(user, url) {
  const routes = [...dashboardRoutes(user, null, { isCloud: true }), CATCH_ALL];
  return matchRoutes(routes, url) ?? [];
}

function leafRoute(user, url) {
  return matchesFor(user, url).at(-1)?.route;
}

afterEach(cleanup);

describe("Settings > Integrations > Webhooks routes", () => {
  it.each([
    [
      null,
      ORG_URL,
      ["dashboard", "settings", "integrations/webhooks/:endpointId"],
    ],
    [
      WS_USER,
      ORG_URL,
      ["dashboard", "settings", "integrations/webhooks/:endpointId"],
    ],
    [
      null,
      WORKSPACE_URL,
      [
        "dashboard",
        "settings",
        "workspace",
        ":workspaceId",
        "integrations/webhooks/:endpointId",
      ],
    ],
    [
      WS_USER,
      WORKSPACE_URL,
      [
        "dashboard",
        "settings",
        "workspace",
        ":workspaceId",
        "integrations/webhooks/:endpointId",
      ],
    ],
  ])("user %j: %s matches the webhook endpoint route", (user, url, chain) => {
    expect(matchesFor(user, url).map((match) => match.route.path)).toEqual(
      chain,
    );
  });

  it.each([
    [ORG_URL, RoleProtection],
    [WORKSPACE_URL, WorkspaceRoleProtection],
  ])("%s renders a protected WebhookEndpointPage", async (url, Protection) => {
    const route = leafRoute(WS_USER, url);
    expect(route).not.toBe(CATCH_ALL);
    expect(route.element.type).toBe(Protection);
    const page = route.element.props.children;
    render(
      <HelmetProvider>
        <Suspense fallback={<div>Loading page</div>}>{page}</Suspense>
      </HelmetProvider>,
    );
    expect(
      await screen.findByText("Webhook Endpoint page"),
    ).toBeInTheDocument();
  });
});
