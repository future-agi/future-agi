import React from "react";
import PropTypes from "prop-types";
import { render, renderHook, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NavSectionVertical } from "src/components/nav-section";
import { paths } from "src/routes/paths";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { isSettingsPath } from "../states";

// Build > Keys and Settings > Organization > API keys open the same personal
// keys page in their respective shells. Settings has no items until a known
// user role loads. The old underscore URL still marks the Build row.
const PROFILE_PATH = "/dashboard/settings/profile-settings";
const LEGACY_KEYS_PATH = "/dashboard/settings/api_keys";
const theme = createTheme({ palette: palette("light"), typography });

const h = vi.hoisted(() => ({
  pathname: "/dashboard/settings/profile-settings",
  user: { organization_role: "Owner", ws_enabled: false },
  workspaceRole: null,
  isCloud: true,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: h.user }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: h.workspaceRole }),
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isCloud: h.isCloud,
    isOSS: !h.isCloud,
    isEE: false,
    isLoading: false,
  }),
}));

vi.mock("src/routes/hooks", async (importOriginal) => ({
  .../** @type {typeof import("src/routes/hooks")} */ (await importOriginal()),
  usePathname: () => h.pathname,
}));

vi.mock("src/sections/settings/BillingV2/useCentralBilling", () => ({
  useCentralBilling: () => ({ visible: false }),
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [] }),
  useWorkspaceFromList: () => ({ workspace: null }),
}));

vi.mock("src/sections/gateway/models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({}),
}));

// Capabilities answer at once (Falcon AI not allowed), so no request leaves.
vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = /** @type {typeof import("src/hooks/useCapabilities")} */ (
    await importOriginal()
  );
  const settled = { isLoading: false, isError: false };
  return {
    ...actual,
    useCapabilities: () => ({ data: { features: {} }, ...settled }),
    useFeatureLocked: () => ({ locked: true, ...settled }),
    useFeatureAllowed: () => ({ allowed: false, reasonCode: null, ...settled }),
  };
});

vi.mock("src/sections/omega/shell/useEarlyAccess", async (importOriginal) => ({
  .../** @type {typeof import("src/sections/omega/shell/useEarlyAccess")} */ (
    await importOriginal()
  ),
  useEarlyAccess: () => ({ data: undefined, isLoading: false, isError: false }),
}));

function Providers({ children }) {
  const [client] = React.useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[h.pathname]}>{children}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

// The navigation module, loaded fresh so a stubbed build mode takes effect.
const loadNav = async () => {
  vi.resetModules();
  return import("../config-navigation");
};

const flatten = (sections) =>
  sections.flatMap((section) =>
    section.items.map((item) => ({ ...item, subheader: section.subheader })),
  );

const settingsItems = (nav) =>
  flatten(
    renderHook(() => nav.useNavSettingsData(), { wrapper: Providers }).result
      .current,
  );

const isKeysItem = (item) =>
  /^(?:api )?keys$/i.test(item.title) ||
  [
    paths.dashboard.keys,
    paths.dashboard.settings.keys,
    LEGACY_KEYS_PATH,
  ].includes(item.path);

const sidebarKeys = (nav) =>
  flatten(
    renderHook(() => nav.useNavData(), { wrapper: Providers }).result.current,
  ).filter(isKeysItem);

const apiKeysItems = (nav) => settingsItems(nav).filter(isKeysItem);

function expectOneBuildLink(nav) {
  const items = sidebarKeys(nav);
  expect(items).toHaveLength(1);
  expect(items[0]).toMatchObject({
    title: "Keys",
    path: paths.dashboard.keys,
    subheader: "BUILD",
  });
  expect(items[0].icon).toBeTruthy();
  return items[0];
}

function expectNoSettingsKeysLink(items) {
  expect(items).toEqual([]);
}

beforeEach(() => {
  h.pathname = PROFILE_PATH;
  h.user = { organization_role: "Owner", ws_enabled: false };
  h.workspaceRole = null;
  h.isCloud = true;
});

afterEach(() => {
  vi.unstubAllEnvs();
});

const ROLES_SHOWN = [
  "Owner",
  "Admin",
  "Member",
  "Viewer",
  "workspace_admin",
  "workspace_member",
  "workspace_viewer",
];

describe("Settings navigation: API keys deduplication", () => {
  it.each(ROLES_SHOWN)(
    "lists Keys only in Build (omits duplicate API keys in Settings) for %s",
    async (role) => {
      h.user = { organization_role: role, ws_enabled: false };
      const nav = await loadNav();
      expectOneBuildLink(nav);
      expectNoSettingsKeysLink(apiKeysItems(nav));
    },
  );

  it.each([
    ["Admin", null],
    ["Admin", "workspace_admin"],
    ["Member", "workspace_admin"],
    ["Member", "workspace_member"],
    ["Member", null],
    ["Viewer", "workspace_viewer"],
  ])(
    "does not duplicate the Build link in Settings for org %s, workspace %s",
    async (orgRole, workspaceRole) => {
      h.user = { organization_role: orgRole, ws_enabled: false };
      h.workspaceRole = workspaceRole;
      const nav = await loadNav();
      expectOneBuildLink(nav);
      expectNoSettingsKeysLink(apiKeysItems(nav));
    },
  );

  it.each([true, false])(
    "omits duplicate API keys in Settings with isCloud=%s while keeping Build Keys",
    async (isCloud) => {
      h.isCloud = isCloud;
      const nav = await loadNav();
      expectOneBuildLink(nav);
      expectNoSettingsKeysLink(apiKeysItems(nav));
    },
  );

  it("keeps Members, MCP server and Org settings together under Organization without API keys", async () => {
    const nav = await loadNav();
    const org = settingsItems(nav)
      .filter((item) => item.subheader === "Organization")
      .map((item) => item.title);
    expect(org).not.toContain("API keys");
    const membersIndex = org.indexOf("Members");
    expect(membersIndex).toBeGreaterThanOrEqual(0);
    expect(org.indexOf("MCP server")).toBe(membersIndex + 1);
    expect(org[membersIndex + 2]).toBe("Org settings");
  });

  it("marks the Build link for the legacy URL and renders no API keys link in Settings", async () => {
    h.pathname = LEGACY_KEYS_PATH;
    const nav = await loadNav();
    expect(expectOneBuildLink(nav).activePath).toBe(LEGACY_KEYS_PATH);

    function Sidebar() {
      return (
        <>
          <NavSectionVertical data={nav.useNavData()} label="Main navigation" />
          <NavSectionVertical
            data={nav.useNavSettingsData()}
            label="Settings"
          />
        </>
      );
    }
    render(<Sidebar />, { wrapper: Providers });
    const mainNav = screen.getByRole("navigation", { name: "Main navigation" });
    const buildLink = within(mainNav).getByRole("link", { name: "Keys" });
    expect(buildLink.getAttribute("aria-current")).toBe("page");

    const panel = screen.getByRole("navigation", { name: "Settings" });
    expect(within(panel).queryByRole("link", { name: /api keys/i })).toBeNull();
    expect(
      panel.querySelector(
        'a[href="/dashboard/keys"], a[href="/dashboard/settings/keys"], a[href="/dashboard/settings/api_keys"]',
      ),
    ).toBeNull();
  });

  it("keeps Build Keys in a prototype build without duplicating it in Settings", async () => {
    vi.stubEnv("VITE_ENVIRONMENT", "local");
    vi.stubEnv("VITE_PROTOTYPE_MODE", "true");
    const nav = await loadNav();
    expectOneBuildLink(nav);
    const items = settingsItems(nav);
    expect(items.map((item) => item.title)).not.toContain("MCP server");
    expectNoSettingsKeysLink(items.filter(isKeysItem));
  });

  it("renders no Settings items while the user is not loaded", async () => {
    h.user = null;
    expect(settingsItems(await loadNav())).toEqual([]);
  });

  it("renders no Settings items while the user's role is not loaded", async () => {
    h.user = { organization_role: undefined, ws_enabled: false };
    expect(settingsItems(await loadNav())).toEqual([]);
  });

  it("renders no Settings items for a role the app does not know", async () => {
    h.user = { organization_role: "Stale", ws_enabled: false };
    expect(settingsItems(await loadNav())).toEqual([]);
  });

  it("keeps Build > Keys outside Settings and MCP server inside Settings", async () => {
    const nav = await loadNav();
    expect(sidebarKeys(nav).map((i) => [i.title, i.path])).toEqual([
      ["Keys", "/dashboard/keys"],
    ]);
    expect(isSettingsPath(paths.dashboard.keys)).toBe(false);
    expect(apiKeysItems(nav)).toEqual([]);

    const { result } = renderHook(() => nav.useNavSettingsData(), {
      wrapper: Providers,
    });
    render(<NavSectionVertical label="Settings" data={result.current} />, {
      wrapper: Providers,
    });
    const rail = screen.getByRole("navigation", { name: "Settings" });
    expect(within(rail).queryByRole("link", { name: "API keys" })).toBeNull();
    expect(
      within(rail)
        .getByRole("link", { name: "MCP server" })
        .getAttribute("href"),
    ).toBe("/dashboard/settings/mcp-server");
  });
});
