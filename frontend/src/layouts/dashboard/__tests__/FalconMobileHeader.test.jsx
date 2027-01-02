/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import DashboardLayout from "../index";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  falconAllowed: true,
  isSidebarOpen: false,
  toggleSidebar: vi.fn(),
  closeSidebar: vi.fn(),
}));

vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: () => false,
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({
    allowed: h.falconAllowed,
    isKnown: true,
    isLoading: false,
    isError: false,
    isFetching: false,
    reason: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: "vertical", themeMode: "light" }),
}));
vi.mock("src/routes/hooks", () => ({
  usePathname: () => useLocation().pathname,
  useRouter: () => ({ push: useNavigate() }),
}));
vi.mock("src/sections/omega/shell/useOmegaConsole", () => ({
  useOmegaConsole: () => ({ enabled: false }),
}));
vi.mock("src/sections/omega/shell/ProductSwitcher", () => ({
  default: () => <div data-testid="product-switcher" />,
}));
vi.mock("src/sections/falcon-ai/FalconAISidebar", () => ({
  default: () => <div data-testid="falcon-sidebar" />,
}));
vi.mock("src/sections/falcon-ai/components/FalconAIFab", () => ({
  default: () => null,
}));
vi.mock("src/sections/falcon-ai/store/useFalconStore", () => ({
  default: (select) =>
    select({
      isSidebarOpen: h.isSidebarOpen,
      closeSidebar: h.closeSidebar,
      toggleSidebar: h.toggleSidebar,
      pendingNavigation: null,
      clearPendingNavigation: vi.fn(),
    }),
}));
vi.mock("src/components/falcon-icon", () => ({
  default: () => <span data-testid="falcon-icon" />,
}));
vi.mock("../WorkspaceSwitcher/CreateWorkspaceModal", () => ({
  default: () => null,
}));
vi.mock("../nav-vertical", () => ({ default: () => null }));
vi.mock("../nav-mini", () => ({ default: () => null }));
vi.mock("../nav-horizontal", () => ({ default: () => null }));
vi.mock("src/components/two-factor-enforcement/TwoFactorBanner", () => ({
  default: () => <div data-testid="two-factor-notice" />,
}));
vi.mock("src/components/no-workspace-access/NoWorkspaceAccessBanner", () => ({
  default: () => null,
}));
vi.mock("src/components/host-update-status/HostUpdateNotice", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/oneview/LegacyParamScrub", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ux/oneview/OneViewStyles", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/RunSources/RerunWithChangesHost", () => ({
  default: () => null,
  routeIdsOf: () => ({}),
}));
vi.mock("src/sections/common/CommandPalette/PaletteBoundary", () => ({
  default: () => null,
}));

function mountAt(path = "/dashboard/evaluations") {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter initialEntries={[path]}>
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

describe("Phone-width Chat launcher in mobile header", () => {
  beforeEach(() => {
    h.falconAllowed = true;
    h.isSidebarOpen = false;
    h.toggleSidebar = vi.fn();
  });

  afterEach(cleanup);

  it("places the Chat launcher in the mobile header end slot and opens chat on click", async () => {
    const user = userEvent.setup();
    mountAt("/dashboard/evaluations");

    const endSlot = screen.getByTestId("omega-mobile-bar-end");
    const button = within(endSlot).getByTestId("falcon-mobile-header-btn");
    expect(button).toHaveAccessibleName("Chat");

    await user.click(button);
    expect(h.toggleSidebar).toHaveBeenCalledTimes(1);
  });

  it("hides the mobile header Chat launcher when Falcon AI is unlicensed", () => {
    h.falconAllowed = false;
    mountAt("/dashboard/evaluations");
    expect(screen.queryByTestId("falcon-mobile-header-btn")).toBeNull();
  });

  it.each([
    "/dashboard/hub",
    "/dashboard/skills",
    "/dashboard/skills/library",
    "/dashboard/falcon-ai",
  ])("hides the mobile header Chat launcher on %s", (path) => {
    mountAt(path);
    expect(screen.queryByTestId("falcon-mobile-header-btn")).toBeNull();
  });

  it("hides the mobile header Chat launcher while the chat sidebar is open", () => {
    h.isSidebarOpen = true;
    mountAt("/dashboard/evaluations");
    expect(screen.queryByTestId("falcon-mobile-header-btn")).toBeNull();
  });
});

// Each of Falcon's places has its own connection. Two of them in one chat showed the
// answer twice, and a Stop in the one was for the last turn that it had asked.
describe("The sidebar", () => {
  beforeEach(() => {
    h.isSidebarOpen = true;
    h.closeSidebar = vi.fn();
  });
  afterEach(() => {
    cleanup();
    h.isSidebarOpen = false;
  });

  it("is there on any other page", async () => {
    mountAt("/dashboard/evaluations");
    expect(await screen.findByTestId("falcon-sidebar")).toBeInTheDocument();
    expect(h.closeSidebar).not.toHaveBeenCalled();
  });

  it("closes and goes when the Chat page opens", async () => {
    mountAt("/dashboard/falcon-ai/chat-1");
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId("falcon-sidebar")).toBeNull();
    expect(h.closeSidebar).toHaveBeenCalled();
  });
});

// The main region is as tall as the window under the bar, and only it scrolls:
// a notice above it pushed the end of every page out of reach.
describe("The two-factor notice", () => {
  afterEach(cleanup);

  it.each(["/dashboard/evaluations", "/dashboard/settings/profile-settings"])(
    "scrolls with the page on %s",
    (path) => {
      mountAt(path);
      const main = screen.getByRole("main");
      expect(within(main).getByTestId("two-factor-notice")).toBeVisible();
      expect(screen.getAllByTestId("two-factor-notice")).toHaveLength(1);
    },
  );
});
