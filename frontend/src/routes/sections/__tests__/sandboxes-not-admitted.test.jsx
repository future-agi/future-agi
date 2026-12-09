import React, { Suspense } from "react";
import { MemoryRouter, Outlet, useLocation, useRoutes } from "react-router-dom";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import {
  ShellTestProviders,
  ensureWebStorage,
} from "src/sections/omega/shell/__tests__/test-providers";

import { mainRoutes } from "../main";
import { omegaDashboardRoutes, omegaSettingsRoutes } from "../omega";

// The walk (gdfa52b step 6): an admin follows the off page's For admins step
// (VITE_OMEGA_CONSOLE=1, restart) on a self-hosted install whose organization
// is not admitted to Sandboxes, and admin and member both got the generic
// "Page not found ... or your role does not have access to it". Off hosted,
// the Sandboxes pages say what is missing and who can fix it; hosted keeps the
// standard not-found page for a withheld product.

const observed = vi.hoisted(() => ({
  response: null,
  orgRole: "Owner",
  role: null,
}));
vi.mock("src/auth/guard", () => ({ AuthGuard: ({ children }) => children }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "u1", organization_role: observed.orgRole },
    role: observed.role,
    logout: () => {},
  }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => observed.response,
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: new Proxy({}, { get: (_, key) => String(key) }),
  PropertyName: new Proxy({}, { get: (_, key) => String(key) }),
}));

function answer(mode, { admitted = [] } = {}) {
  const data = capabilitiesAnswer({ admitted });
  data.features.omega_part_hosted_sandboxes = {
    allowed: false,
    reason_code: "PRODUCT_NOT_ADMITTED",
  };
  return {
    data: { ...data, display_mode: mode },
    isLoading: false,
    isError: false,
  };
}

const URLS = [
  "/dashboard/sandboxes",
  "/dashboard/sandboxes/sb_1/files",
  "/dashboard/settings/sandboxes",
];
const ADMINS = [
  ["Owner", null],
  ["Admin", null],
  ["Member", "workspace_admin"],
];
const MEMBERS = [
  ["Member", null],
  ["Viewer", "workspace_viewer"],
  [null, null],
];
const SELF_HOSTED = ["oss", "enterprise"];

function Location() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

function Routes() {
  return useRoutes([
    {
      path: "/dashboard",
      element: (
        <div data-testid="host-layout">
          <Outlet />
        </div>
      ),
      children: [
        ...omegaDashboardRoutes({ enabled: true, pending: false }),
        {
          path: "settings",
          children: omegaSettingsRoutes({ enabled: true, pending: false }),
        },
      ],
    },
    ...mainRoutes,
  ]);
}

function renderAt(url) {
  render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[url]}>
        <Suspense fallback={null}>
          <Routes />
        </Suspense>
        <Location />
      </MemoryRouter>
    </ShellTestProviders>,
  );
}

beforeEach(() => {
  ensureWebStorage();
  observed.orgRole = "Owner";
  observed.role = null;
});
afterEach(() => cleanup());

describe.each(SELF_HOSTED)(
  "Sandboxes not admitted on a %s deployment",
  (mode) => {
    beforeEach(() => {
      observed.response = answer(mode);
    });

    describe.each(URLS)("at %s", (url) => {
      it.each(ADMINS)(
        "tells %s / %s what is missing and how to admit it, not a 404",
        async (orgRole, role) => {
          observed.orgRole = orgRole;
          observed.role = role;
          renderAt(url);
          const page = await screen.findByTestId("sandboxes-not-admitted");
          expect(screen.getByTestId("location")).toHaveTextContent(url);
          expect(screen.queryByText(/page not found/i)).toBeNull();
          expect(screen.getByTestId("host-layout")).toContainElement(page);
          expect(
            screen.getByRole("heading", {
              name: "Sandboxes aren't turned on for this organization",
            }),
          ).toBeVisible();
          expect(page).toHaveTextContent(
            "This organization isn't admitted to Sandboxes.",
          );
          expect(page).toHaveTextContent(/your deployment admin/);
          fireEvent.click(screen.getByRole("button", { name: "For admins" }));
          const details = screen.getByTestId("feature-off-admin-details");
          expect(details).toHaveTextContent(
            "python manage.py omega_rollout allow sandboxes --org",
          );
          expect(details).toHaveTextContent("omega_rollout.operate_rollout");
          expect(details).toHaveTextContent("/omega/api");
          expect(
            screen.getByRole("link", { name: /Read setup guide/ }),
          ).toHaveAttribute(
            "href",
            "https://github.com/future-agi/future-agi/blob/main/INSTALLATION.md#omega-gateway-optional",
          );
        },
      );

      it.each(MEMBERS)(
        "tells %s / %s who to ask, not a 404",
        async (orgRole, role) => {
          observed.orgRole = orgRole;
          observed.role = role;
          renderAt(url);
          const page = await screen.findByTestId("sandboxes-not-admitted");
          expect(screen.getByTestId("location")).toHaveTextContent(url);
          expect(screen.queryByText(/page not found/i)).toBeNull();
          expect(page).toHaveTextContent(
            "This organization isn't admitted to Sandboxes.",
          );
          expect(page).toHaveTextContent(
            "Ask your workspace admin (an Owner or Admin of this workspace) to get Sandboxes turned on.",
          );
          expect(page).not.toHaveTextContent(/your deployment admin/);
          expect(
            screen.getByRole("button", { name: "Copy link for your admin" }),
          ).toBeVisible();
        },
      );
    });
  },
);

describe("hosted keeps the standard not-found page", () => {
  beforeEach(() => {
    observed.response = answer("cloud");
  });

  it.each(
    URLS.flatMap((url) =>
      [...ADMINS, ...MEMBERS].map(([orgRole, role]) => [url, orgRole, role]),
    ),
  )("%s as %s / %s", async (url, orgRole, role) => {
    observed.orgRole = orgRole;
    observed.role = role;
    renderAt(url);
    expect(
      await screen.findByRole(
        "heading",
        { name: /page not found/i },
        { timeout: 5000 },
      ),
    ).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("/404");
    expect(screen.queryByTestId("sandboxes-not-admitted")).toBeNull();
  });
});

it("an admitted self-hosted workspace never sees the not-admitted page", async () => {
  observed.response = answer("oss", { admitted: ["sandboxes"] });
  renderAt("/dashboard/settings/sandboxes");
  // The real settings page starts; the gate let it through.
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(screen.queryByTestId("sandboxes-not-admitted")).toBeNull();
  expect(screen.getByTestId("location")).toHaveTextContent(
    "/dashboard/settings/sandboxes",
  );
});
