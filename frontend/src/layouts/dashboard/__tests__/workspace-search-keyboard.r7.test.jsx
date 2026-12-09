/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import DashboardLayout from "../index";
import { useSettingsOpen } from "../states";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

// The workspace search on the keyboard, in the real shell: the sidebar
// switcher at 1440 px and the switcher inside the navigation drawer that the
// mobile bar opens at 390 px. Focus never falls to the page body, neither
// after Enter on a workspace nor after the reload that a switch does.
const h = vi.hoisted(() => ({
  width: 1440,
  workspaces: [],
  switchWorkspace: vi.fn(),
}));

vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: (query, start) =>
    query === "down"
      ? h.width < ({ xs: 0, md: 900, lg: 1200 }[start] ?? 1200)
      : h.width >= ({ xs: 0, md: 900, lg: 1200 }[start] ?? 1200),
}));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({
    themeLayout: "vertical",
    themeMode: "light",
    onUpdate: () => {},
  }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: false }),
  useCapabilities: () => ({ features: {}, isLoading: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      name: "Pat",
      email: "pat@example.com",
      ws_enabled: true,
      organization_role: "Member",
    },
    logout: () => {},
  }),
}));
vi.mock("src/auth/sign-out", () => ({ signOutToSignIn: () => {} }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "o1",
    currentOrganizationDisplayName: "Acme",
    currentOrganizationRole: "Member",
    orgLevel: 1,
    switchOrganization: () => {},
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "w1",
    currentWorkspaceDisplayName: "Workspace 1",
    currentWorkspaceRole: "Member",
    switchWorkspace: h.switchWorkspace,
    updateWorkspaceName: () => {},
  }),
}));
vi.mock("../WorkspaceSwitcher/workspaceChoice", () => ({
  requestWorkspaceChoice: (id, previousId, landing) =>
    h.switchWorkspace(id, previousId, landing),
  applyWorkspaceChoice: vi.fn(),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: h.workspaces,
    fetchNextPage: () => {},
    isPending: false,
    isFetchingNextPage: false,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true, isSuccess: true }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: () => {},
}));
vi.mock("src/routes/hooks", () => ({
  usePathname: () => useLocation().pathname,
  useRouter: () => ({ push: useNavigate() }),
}));
vi.mock("src/sections/falcon-ai/FalconAISidebar", () => ({
  default: () => null,
}));
vi.mock("src/sections/falcon-ai/components/FalconAIFab", () => ({
  default: () => null,
}));
vi.mock("src/sections/falcon-ai/store/useFalconStore", () => ({
  default: (select) =>
    select({ pendingNavigation: null, clearPendingNavigation: () => {} }),
}));
vi.mock("../WorkspaceSwitcher/CreateWorkspaceModal", () => ({
  default: () => null,
}));
vi.mock("../WorkspaceSwitcher/CreateOrganizationModal", () => ({
  default: () => null,
}));
vi.mock("../WorkspaceSwitcher/SelectOrganization", () => ({
  default: () => null,
}));
vi.mock("src/pages/dashboard/settings/UserManagementV2/AllActionForm", () => ({
  default: () => null,
}));
vi.mock("src/components/two-factor-enforcement/TwoFactorBanner", () => ({
  default: () => null,
}));
vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("src/components/nav-section", () => ({
  NavSectionVertical: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/omega/shell/NavBrandRow", () => ({
  default: () => <div>Brand</div>,
}));
vi.mock("../useShellNavData", () => ({ useShellNavData: () => [] }));
vi.mock("../sos-mode-banner", () => ({ default: () => null }));
vi.mock("../config-navigation", () => ({
  useNavData: () => [],
  useNavUpgradeData: () => [],
  useNavSettingsData: () => [],
  useNavDashBoardData: () => [],
  useWorkspaceSettingsNav: () => null,
  useNavGatewayData: () => [],
}));

const originalMatchMedia = window.matchMedia;
const originalInnerWidth = window.innerWidth;

function installViewport(width) {
  h.width = width;
  window.innerWidth = width;
  window.matchMedia = (query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    let matches = Boolean(min || max);
    if (min && width < Number(min[1])) matches = false;
    if (max && width > Number(max[1])) matches = false;
    return {
      matches,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    };
  };
}

function mount() {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter initialEntries={["/dashboard/gateway/models"]}>
          <HelmetProvider>
            <DashboardLayout>
              <div>Page content</div>
            </DashboardLayout>
          </HelmetProvider>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

const notOnBody = () => {
  expect(document.activeElement).not.toBe(document.body);
  expect(document.activeElement).not.toBeNull();
};

// Press Enter (or Space) on whatever has focus.
async function press(key) {
  await userEvent.keyboard(key === " " ? " " : `{${key}}`);
}

// Reaches the Switch workspace trigger by keyboard: at 390 it is in the
// navigation drawer the mobile bar opens.
async function reachSwitcher(width) {
  if (width < 640) {
    const openNav = screen.getByRole("button", { name: "Open navigation" });
    openNav.focus();
    await press("Enter");
    const drawer = await screen.findByRole("navigation", {
      name: "Main navigation",
    });
    return within(drawer).getByRole("button", { name: "Switch workspace" });
  }
  return screen.getByRole("button", { name: "Switch workspace" });
}

async function searchFromTrigger(trigger, openKey) {
  trigger.focus();
  await press(openKey);
  const menu = await screen.findByRole("dialog", {
    name: "Workspace and account",
  });
  notOnBody();
  await userEvent.keyboard("{ArrowDown}");
  const row = within(menu).getByRole("button", { name: "Workspace 1" });
  expect(row).toHaveFocus();
  await press(openKey);
  const list = await screen.findByRole("group", { name: "Workspaces" });
  const search = within(list).getByRole("textbox", {
    name: "Search workspaces",
  });
  await waitFor(() => expect(search).toHaveFocus());
  return { menu, row, list, search };
}

beforeEach(() => {
  h.switchWorkspace.mockReset();
  h.switchWorkspace.mockResolvedValue(undefined);
  h.workspaces = Array.from({ length: 12 }, (_, i) => ({
    id: `w${i + 1}`,
    name: `Workspace ${i + 1}`,
  }));
  sessionStorage.clear();
  useSettingsOpen.setState({ settingOpen: false });
});
afterEach(() => {
  cleanup();
  window.matchMedia = originalMatchMedia;
  window.innerWidth = originalInnerWidth;
});

describe.each([
  ["desktop sidebar", 1440],
  ["mobile bar and drawer", 390],
])("workspace search by keyboard, %s at %i px", (_label, width) => {
  beforeEach(() => installViewport(width));

  it.each([
    ["Enter", "Enter"],
    ["Space", " "],
  ])(
    "%s opens the menu and the workspace list on its search box; typing on a row goes to the search, arrows move rows",
    async (_name, key) => {
      mount();
      const trigger = await reachSwitcher(width);
      const { list, search } = await searchFromTrigger(trigger, key);
      await userEvent.keyboard("{ArrowDown}{ArrowDown}");
      expect(
        within(list).getByRole("button", { name: "Workspace 2" }),
      ).toHaveFocus();
      await userEvent.keyboard("{ArrowUp}");
      expect(
        within(list).getByRole("button", { name: "Workspace 1" }),
      ).toHaveFocus();
      await userEvent.keyboard("7");
      expect(search).toHaveFocus();
      expect(search).toHaveValue("7");
      expect(
        within(list).getByRole("button", { name: "Workspace 7" }),
      ).toBeInTheDocument();
      expect(
        within(list).queryByRole("button", { name: "Workspace 2" }),
      ).toBeNull();
    },
  );

  it("Escape closes the list, then the menu, and focus returns to the trigger", async () => {
    mount();
    const trigger = await reachSwitcher(width);
    const { row } = await searchFromTrigger(trigger, "Enter");
    await userEvent.keyboard("{Escape}");
    expect(row).toHaveFocus();
    expect(screen.queryByRole("group", { name: "Workspaces" })).toBeNull();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(
      screen.queryByRole("dialog", { name: "Workspace and account" }),
    ).toBeNull();
    if (width < 640) {
      // The drawer is still open around the switcher.
      expect(
        screen.getByRole("navigation", { name: "Main navigation" }),
      ).toContainElement(trigger);
    }
  });

  it("Enter on a workspace keeps focus in the menu, and after the reload focus is back on the switcher's way in, never on the page body", async () => {
    mount();
    const trigger = await reachSwitcher(width);
    const { menu, list } = await searchFromTrigger(trigger, "Enter");
    await userEvent.keyboard("workspace 5{ArrowDown}");
    expect(
      within(list).getByRole("button", { name: "Workspace 5" }),
    ).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    await waitFor(() => expect(h.switchWorkspace).toHaveBeenCalledTimes(1));
    expect(h.switchWorkspace.mock.calls[0][0]).toBe("w5");
    notOnBody();
    expect(
      within(menu).getByRole("button", { name: "Workspace 1" }),
    ).toHaveFocus();

    // The switch reloads the page: a fresh shell at the same width.
    cleanup();
    mount();
    const wayIn =
      width < 640
        ? screen.getByRole("button", { name: "Open navigation" })
        : screen.getByRole("button", { name: "Switch workspace" });
    await waitFor(() => expect(wayIn).toHaveFocus());
    notOnBody();

    if (width < 640) {
      // From there the switcher is one Enter away, and the note was used
      // once: opening the drawer does not move focus again later.
      await press("Enter");
      const drawer = await screen.findByRole("navigation", {
        name: "Main navigation",
      });
      notOnBody();
      expect(
        within(drawer).getByRole("button", { name: "Switch workspace" }),
      ).toBeInTheDocument();
    }

    // A later, ordinary load does not take focus.
    cleanup();
    mount();
    expect(document.activeElement).toBe(document.body);
  });
});
