// INT12: the Ask AI launcher sits in one place and looks the same on every
// product: the labelled floating button at the bottom right, also on the
// routes that show the mobile bar (no second "Ask AI" button in the bar).
import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter, Outlet, useLocation, useRoutes } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  ShellTestProviders,
  ensureWebStorage,
  installViewport,
} from "src/sections/omega/shell/__tests__/test-providers";
import { resetHostPathForTests } from "src/sections/omega/shell/products";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";

import DashboardLayout from "..";

const falcon = vi.hoisted(() => ({
  allowed: true,
  state: {
    isSidebarOpen: false,
    toggleSidebar: () => {},
    pendingNavigation: null,
    clearPendingNavigation: () => {},
  },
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
vi.mock("src/hooks/useCapabilities", async (original) => {
  const { capabilitiesAnswer } = await import(
    "src/sections/omega/shell/__tests__/rollout-answer"
  );
  return {
    .../** @type {typeof import("src/hooks/useCapabilities")} */ (
      await original()
    ),
    useFeatureLocked: () => ({
      locked: true,
      isLoading: false,
      isError: false,
    }),
    CAPABILITIES_QUERY_KEY: ["capabilities"],
    useFeatureAllowed: () => ({ allowed: falcon.allowed }),
    useCapabilities: () => ({
      data: capabilitiesAnswer(),
      isLoading: false,
      isError: false,
    }),
  };
});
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
vi.mock("src/layouts/dashboard/WorkspaceSwitcher/CreateWorkspaceModal", () => ({
  default: () => null,
}));
vi.mock("src/layouts/dashboard/NavGatewayPanel", () => ({
  default: () => null,
}));
vi.mock("src/components/two-factor-enforcement/TwoFactorBanner", () => ({
  default: () => null,
}));
// The sidebar opens a socket; this file tests where its launcher sits.
vi.mock("src/sections/falcon-ai/FalconAISidebar", () => ({
  default: () => null,
}));
vi.mock("src/sections/falcon-ai/store/useFalconStore", () => {
  const store = (selector) => selector(falcon.state);
  // The command palette (mounted by the layout) subscribes to Falcon resets.
  store.getState = () => falcon.state;
  store.subscribe = () => () => {};
  return { default: store };
});
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: "vertical", onUpdate: () => {} }),
}));

// The layout reads only the path; stand-in pages keep the test on placement.
const page = (id) => <div data-testid={id}>page</div>;
function App() {
  return useRoutes([
    {
      path: "/dashboard",
      element: <DashboardLayoutOutlet />,
      children: [
        { path: "develop", element: page("host-develop") },
        { path: "falcon-ai", element: page("falcon-page") },
        { path: "studio", element: page("omega-tab-studio") },
        { path: "deployments", element: page("omega-tab-deployments") },
        { path: "deployments/new", element: page("omega-tab-deployment-new") },
        {
          path: "deployments/:id/:tab?",
          element: page("omega-tab-deployment"),
        },
        { path: "sandboxes", element: page("omega-tab-sandboxes") },
        { path: "sandboxes/:id/:tab?", element: page("omega-tab-sandbox") },
        { path: "settings/sandboxes", element: page("sandbox-settings") },
        { path: "hub", element: page("hub-browse") },
      ],
    },
  ]);
}

function DashboardLayoutOutlet() {
  return (
    <DashboardLayout>
      <Outlet />
    </DashboardLayout>
  );
}

function LocationProbe({ into }) {
  into.pathname = useLocation().pathname;
  return null;
}
LocationProbe.propTypes = { into: PropTypes.object.isRequired };

function renderAt(path) {
  const location = { pathname: null };
  render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[path]}>
        <App />
        <LocationProbe into={location} />
      </MemoryRouter>
    </ShellTestProviders>,
  );
  return location;
}

// The launcher's own name ("Ask AI assistant" on the labelled bar button,
// "Ask the AI assistant" on the round floating one). The navigation's
// "Falcon AI" page entry is not it.
const LAUNCHER = /^(Ask (the )?AI assistant|Falcon AI)$/;
const launchers = () =>
  screen
    .queryAllByRole("button", { name: LAUNCHER })
    .filter((el) => !el.closest("#nav-section-vertical"));

describe("the Ask AI launcher is one floating button everywhere", () => {
  const originalMatchMedia = window.matchMedia;
  beforeEach(() => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    ensureWebStorage();
    falcon.allowed = true;
    falcon.state = {
      isSidebarOpen: false,
      toggleSidebar: vi.fn(),
      pendingNavigation: null,
      clearPendingNavigation: () => {},
    };
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    window.matchMedia = originalMatchMedia;
    resetHostPathForTests();
    useShortcutStore.getState().setPaletteOpen(false);
  });

  it.each([
    [390, "/dashboard/sandboxes", "omega-tab-sandboxes"],
    [390, "/dashboard/studio", "omega-tab-studio"],
    [390, "/dashboard/develop", "host-develop"],
    [1280, "/dashboard/develop", "host-develop"],
  ])(
    "at %i px on %s it is the labelled floating button, not a bar button",
    async (width, path, testId) => {
      installViewport(width);
      renderAt(path);
      await screen.findByTestId(testId);
      const [only, ...rest] = launchers();
      expect(rest).toEqual([]);
      expect(only).toHaveClass("MuiFab-root");
      expect(only).not.toHaveAttribute("data-placement", "bar");
      expect(only).toHaveTextContent("Ask AI");
      expect(only).toHaveStyle({
        position: "fixed",
        bottom: "16px",
        right: "12px",
      });
    },
  );
});
