import React from "react";
import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import {
  MemoryRouter,
  Navigate,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";

import RoleProtection from "src/routes/components/role-protection";
import SandboxesGate from "src/sections/omega/shell/SandboxesNotAdmitted";
import { SETTINGS_PATHS_OPENING_AI_GATEWAY } from "src/layouts/dashboard/config-navigation";

import { dashboardRoutes } from "../dashboard";
import { SANDBOX_SETTINGS_ROLES } from "../omega";

// Pins what Settings → Sandboxes and Settings → Connectors render, and keeps
// the Settings menu's "In AI Gateway" cue list in step with the Settings
// routes that send the user into AI Gateway. Settings → Sandboxes is a real
// Settings page; Settings → Connectors redirects to AI Gateway Connectors.

const OMEGA_ON = { enabled: true, pending: false };
const LAZY = Symbol.for("react.lazy");

function settingsChildren() {
  const [dashboard] = dashboardRoutes(null, null, {
    isCloud: true,
    omega: OMEGA_ON,
  });
  const settings = dashboard.children.find((r) => r.path === "settings");
  return settings.children;
}

function settingsRoute(path) {
  return settingsChildren().find((r) => r.path === path);
}

// The element a route finally renders, past its role and product gates.
function unwrap(element) {
  let current = element;
  while (
    current &&
    (current.type === RoleProtection || current.type === SandboxesGate)
  ) {
    current = React.Children.only(current.props.children);
  }
  return current;
}

function isRedirect(element) {
  if (!element || typeof element.type === "string") return false;
  if (element.type === Navigate) return true;
  return /Redirect$/.test(element.type?.name || "");
}

function Landed() {
  const { pathname } = useLocation();
  return <div data-testid="landed">{pathname}</div>;
}

// Where a redirecting Settings route sends the user.
function landingPath(path, element) {
  const { getByTestId, unmount } = render(
    <MemoryRouter initialEntries={[`/dashboard/settings/${path}`]}>
      <Routes>
        <Route path={`/dashboard/settings/${path}`} element={element} />
        <Route path="*" element={<Landed />} />
      </Routes>
    </MemoryRouter>,
  );
  const landed = getByTestId("landed").textContent;
  unmount();
  return landed;
}

describe("Settings → Sandboxes and Settings → Connectors routes", () => {
  it("serves Settings → Sandboxes as a real page behind the sandbox admin gate", () => {
    const route = settingsRoute("sandboxes");
    expect(route).toBeTruthy();
    expect(route.element.type).toBe(SandboxesGate);
    const roleGate = React.Children.only(route.element.props.children);
    expect(roleGate.type).toBe(RoleProtection);
    expect(roleGate.props.allowedRoles).toEqual(SANDBOX_SETTINGS_ROLES);
    const page = unwrap(route.element);
    expect(isRedirect(page)).toBe(false);
    expect(page.type.$$typeof).toBe(LAZY);
  });

  it("keeps the Settings → Connectors route behind its role gate", () => {
    // Its destination is pinned by the route-derived cue list below and by
    // routes/__tests__/connectorsRouteDestination.test.js.
    const route = settingsRoute("connectors");
    expect(route).toBeTruthy();
    expect(route.element.type).toBe(RoleProtection);
    expect(route.element.props.allowedRoles).toEqual(
      expect.arrayContaining([
        "Owner",
        "Admin",
        "Member",
        "workspace_admin",
        "workspace_member",
      ]),
    );
  });
});

describe("Settings routes that open AI Gateway", () => {
  it("lists exactly the Settings routes that land in AI Gateway, so their menu items carry the cue", () => {
    const opensGateway = settingsChildren()
      .filter((route) => route.path && route.element)
      .filter((route) => isRedirect(unwrap(route.element)))
      .filter((route) =>
        landingPath(route.path, unwrap(route.element)).startsWith(
          "/dashboard/gateway",
        ),
      )
      .map((route) => `/dashboard/settings/${route.path}`)
      .sort();

    expect(opensGateway).toEqual([...SETTINGS_PATHS_OPENING_AI_GATEWAY].sort());
  });
});
