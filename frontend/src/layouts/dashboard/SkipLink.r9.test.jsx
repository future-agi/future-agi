/* eslint-disable react/prop-types -- test double components omit PropTypes */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DashboardLayout from "./index";
import { useSettingsOpen } from "./states";
import { HelmetProvider } from "react-helmet-async";
import GatewayPageFrame from "src/sections/gateway/components/frame/GatewayPageFrame";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({ width: 390, layout: "vertical" }));
vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: (query, start) =>
    query === "down"
      ? h.width < ({ xs: 0, md: 900, lg: 1200 }[start] ?? 1200)
      : h.width >= ({ xs: 0, md: 900, lg: 1200 }[start] ?? 1200),
}));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: h.layout }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: false }),
  useCapabilities: () => ({ features: {}, isLoading: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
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
vi.mock("./WorkspaceSwitcher/CreateWorkspaceModal", () => ({
  default: () => null,
}));
vi.mock("./WorkspaceSwitcher/WorkspaceSwitcher", () => ({
  default: () => null,
}));
vi.mock("src/components/two-factor-enforcement/TwoFactorBanner", () => ({
  default: () => null,
}));
vi.mock("src/components/logo", () => ({
  default: () => <div>Primary navigation</div>,
}));
vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("src/components/nav-section", () => ({
  NavSectionVertical: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/omega/shell/NavBrandRow", () => ({
  default: () => <div>Primary navigation</div>,
}));
vi.mock("./useShellNavData", () => ({ useShellNavData: () => [] }));
vi.mock("./sos-mode-banner", () => ({ default: () => null }));
vi.mock("./nav-mini", () => ({ default: () => <div>Mini navigation</div> }));
vi.mock("./nav-horizontal", () => ({
  default: () => <div>Horizontal navigation</div>,
}));
vi.mock("./config-navigation", () => ({
  useNavData: () => [],
  useNavUpgradeData: () => [],
  useNavSettingsData: () => [],
  useNavDashBoardData: () => [],
  useWorkspaceSettingsNav: () => null,
  useNavGatewayData: () => [
    {
      items: [
        { title: "Models", path: "/dashboard/gateway/models", icon: "catalog" },
        {
          title: "Request Logs",
          path: "/dashboard/gateway/logs",
          icon: "logs",
        },
      ],
    },
  ],
}));

function Location() {
  const { pathname } = useLocation();
  return (
    <>
      <output data-testid="path">{pathname}</output>
      <GatewayPageFrame
        title={pathname.endsWith("logs") ? "Request logs" : "Models"}
      />
    </>
  );
}
function mount(path = "/dashboard/gateway/models") {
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
              <Location />
              <button type="button">Page action</button>
            </DashboardLayout>
          </HelmetProvider>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}
beforeEach(() => {
  h.width = 390;
  h.layout = "vertical";
  useSettingsOpen.setState({ settingOpen: false });
});
afterEach(cleanup);

describe("Skip to content", () => {
  it.each([
    ["at 390", 390],
    ["at 1440", 1440],
  ])(
    "moves focus past the top bar so the next Tab reaches the page %s",
    async (_label, width) => {
      h.width = width;
      const user = userEvent.setup();
      mount("/dashboard/gateway/models");
      const main = screen.getByRole("main");
      expect(document.querySelectorAll("main")).toHaveLength(1);

      const skip = screen.getByRole("link", { name: "Skip to content" });
      skip.focus();
      await user.keyboard("{Enter}");

      const target = document.activeElement;
      expect(main.contains(target)).toBe(true);
      // The focus target never contains the top bar and sits after it.
      const openNav = screen.queryByRole("button", { name: "Open navigation" });
      if (openNav) {
        expect(target.contains(openNav)).toBe(false);
        expect(
          openNav.compareDocumentPosition(target) &
            Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy();
      }

      await user.tab();
      expect(document.activeElement).not.toBe(openNav);
      expect(
        screen
          .queryByTestId("omega-mobile-bar")
          ?.contains(document.activeElement) ?? false,
      ).toBe(false);
      expect(main.contains(document.activeElement)).toBe(true);
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Page action" }),
      );
    },
  );
});
