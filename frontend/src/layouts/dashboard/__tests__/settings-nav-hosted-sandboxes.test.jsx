import React, { Suspense } from "react";
import PropTypes from "prop-types";
import { MemoryRouter, useLocation, useRoutes } from "react-router-dom";
import {
  cleanup,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  NavSectionVertical,
  NavSectionMini,
  NavSectionHorizontal,
} from "src/components/nav-section";
import { omegaSettingsRoutes } from "src/routes/sections/omega";
import { mainRoutes } from "src/routes/sections/main";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import { ShellTestProviders } from "src/sections/omega/shell/__tests__/test-providers";
import { useNavSettingsData } from "../config-navigation";

const observed = vi.hoisted(() => ({
  response: null,
  orgRole: "Owner",
  workspaceRole: null,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      id: "settings-owner-fixture",
      organization_role: observed.orgRole,
      role: observed.workspaceRole || observed.orgRole,
      ws_enabled: false,
    },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: observed.workspaceRole }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  // The admission/hosted-withheld classifier and nav renderers remain real.
  useCapabilities: () => observed.response,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isCloud: observed.response?.data?.display_mode === "cloud",
  }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [] }),
  useWorkspaceFromList: () => ({ workspace: null }),
}));
vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({ visible: false }),
}));
vi.mock("src/sections/omega/shell/useEarlyAccess", async (importOriginal) => ({
  ...(await importOriginal()),
  useEarlyAccess: () => ({ data: undefined }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: new Proxy({}, { get: (_, key) => String(key) }),
  PropertyName: new Proxy({}, { get: (_, key) => String(key) }),
}));

const SETTINGS_PATH = "/dashboard/settings/profile-settings";
const SANDBOX_PATH = "/dashboard/settings/sandboxes";
const ADMIN_ROLES = [
  ["Owner", null],
  ["Admin", null],
  ["Member", "workspace_admin"],
];
const entries = (sections) =>
  sections
    .flatMap((section) => section.items)
    .filter((item) => item.title === "Sandboxes");

function answer({ mode = "cloud", admitted = [], paused = [] } = {}) {
  const data = capabilitiesAnswer({ admitted, paused });
  // The hosted part is not in OMEGA_PART, so capabilitiesAnswer() never emits it; the real
  // hostedWithheld() classifier requires its explicit denial (as the sidebar tests seed it).
  data.features.omega_part_hosted_sandboxes = {
    allowed: false,
    reason_code: "PRODUCT_NOT_ADMITTED",
  };
  return {
    data: {
      ...data,
      deployment_flavor:
        mode === "cloud" ? "cloud_image" : "self_hosted_ee_image",
      display_mode: mode,
    },
    isLoading: false,
    isError: false,
  };
}

beforeEach(() => {
  vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
  observed.orgRole = "Owner";
  observed.workspaceRole = null;
  observed.response = answer();
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

function Providers({ children }) {
  return (
    <ShellTestProviders>
      <MemoryRouter initialEntries={[SETTINGS_PATH]}>{children}</MemoryRouter>
    </ShellTestProviders>
  );
}
Providers.propTypes = { children: PropTypes.node };

function Location() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

function SettingsNav({ Section = NavSectionVertical }) {
  const data = useNavSettingsData();
  return (
    <>
      <button type="button">Before</button>
      <Section data={data} />
      <button type="button">After</button>
      <Location />
    </>
  );
}
SettingsNav.propTypes = { Section: PropTypes.elementType };

// Sandboxes policy lives under /dashboard/sandboxes header ("Settings") and
// remains reachable at /dashboard/settings/sandboxes, without cluttering the
// Settings sidebar across roles, deployment modes, or withheld states.
describe.each(ADMIN_ROLES)(
  "Settings sidebar omits Sandboxes for %s / %s",
  (orgRole, workspaceRole) => {
    beforeEach(() => {
      observed.orgRole = orgRole;
      observed.workspaceRole = workspaceRole;
    });

    it("omits Sandboxes from Workspace Settings when hosted-withheld", () => {
      const { result } = renderHook(() => useNavSettingsData(), {
        wrapper: Providers,
      });
      expect(entries(result.current)).toEqual([]);
    });

    it.each([
      ["full", NavSectionVertical],
      ["mini", NavSectionMini],
      ["horizontal", NavSectionHorizontal],
    ])(
      "does not render Sandboxes in %s Settings navigation",
      (_layout, Section) => {
        render(<SettingsNav Section={Section} />, { wrapper: Providers });
        expect(screen.queryByText("Sandboxes", { exact: true })).toBeNull();
      },
    );
  },
);

it.each([
  ["Member", null],
  ["Member", "workspace_member"],
  ["Member", "workspace_viewer"],
  ["Viewer", null],
  ["Viewer", "workspace_viewer"],
  ["workspace_member", "workspace_member"],
  ["workspace_viewer", "workspace_viewer"],
  [undefined, "workspace_admin"],
  ["unknown", "workspace_admin"],
])("does not add Settings Sandboxes for %s / %s", (orgRole, workspaceRole) => {
  observed.orgRole = orgRole;
  observed.workspaceRole = workspaceRole;
  const { result } = renderHook(() => useNavSettingsData(), {
    wrapper: Providers,
  });
  expect(entries(result.current)).toEqual([]);
  render(<SettingsNav />, { wrapper: Providers });
  expect(screen.queryByText("Sandboxes", { exact: true })).toBeNull();
});

it.each([
  ["cloud", []],
  ["cloud", ["sandboxes"]],
  ["enterprise", []],
  ["oss", []],
  ["preview", []],
])(
  "omits Sandboxes from Settings sidebar even when %s admitted/paused=%j (direct route still registered)",
  (mode, paused) => {
    observed.response = answer({ mode, admitted: ["sandboxes"], paused });
    const { result } = renderHook(() => useNavSettingsData(), {
      wrapper: Providers,
    });
    expect(entries(result.current)).toEqual([]);
    expect(omegaSettingsRoutes().map((route) => route.path)).toContain(
      "sandboxes",
    );
  },
);

it.each(["enterprise", "oss", "oss_locked", "preview", "unknown", null])(
  "adds nothing for a denied non-hosted or unknown mode %s",
  (mode) => {
    observed.response = answer({ mode });
    const { result } = renderHook(() => useNavSettingsData(), {
      wrapper: Providers,
    });
    expect(entries(result.current)).toEqual([]);
  },
);

it.each([[], ["sandboxes"]])(
  "keeps master-OFF unchanged with admission %j",
  (admitted) => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    observed.response = answer({ admitted });
    const { result } = renderHook(() => useNavSettingsData(), {
      wrapper: Providers,
    });
    expect(entries(result.current)).toEqual([]);
    // The same settings paths as with the switch on, each the not-enabled
    // page, so a deep link says why instead of a 404.
    expect(omegaSettingsRoutes().map((route) => route.path)).toEqual([
      "sandboxes",
      "early-access",
    ]);
  },
);

it.each([
  { isLoading: true },
  { isError: true },
  { data: undefined, isLoading: true },
  { data: undefined },
])("invents nothing from a loading/missing/failed answer %j", (state) => {
  observed.response = { ...answer(), ...state };
  const { result } = renderHook(() => useNavSettingsData(), {
    wrapper: Providers,
  });
  expect(entries(result.current)).toEqual([]);
});

function SettingsRoutes() {
  return useRoutes([
    { path: "/dashboard/settings", children: omegaSettingsRoutes() },
    ...mainRoutes,
  ]);
}

it.each(ADMIN_ROLES)(
  "still renders the real not-found page for the direct URL as %s / %s",
  async (orgRole, workspaceRole) => {
    observed.orgRole = orgRole;
    observed.workspaceRole = workspaceRole;
    render(
      <ShellTestProviders>
        <MemoryRouter initialEntries={[SANDBOX_PATH]}>
          <Suspense fallback={null}>
            <SettingsRoutes />
          </Suspense>
          <Location />
        </MemoryRouter>
      </ShellTestProviders>,
    );
    expect(
      // The first test in the file also loads the lazy 404 page, which
      // can take longer than findBy's 1 s default on a cold run.
      await screen.findByRole(
        "heading",
        { name: /page not found/i },
        { timeout: 5000 },
      ),
    ).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("/404");
    expect(screen.queryByText("Not available in this deployment")).toBeNull();
  },
);
