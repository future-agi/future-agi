/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DashboardLayout from "../index";
import { useSettingsOpen } from "../states";
import { HelmetProvider } from "react-helmet-async";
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
vi.mock("src/hooks/useCapabilities", () => ({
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
vi.mock("../WorkspaceSwitcher/CreateWorkspaceModal", () => ({
  default: () => null,
}));
vi.mock("../WorkspaceSwitcher/WorkspaceSwitcher", () => ({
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
vi.mock("../useShellNavData", () => ({ useShellNavData: () => [] }));
vi.mock("../sos-mode-banner", () => ({ default: () => null }));
vi.mock("../nav-mini", () => ({ default: () => <div>Mini navigation</div> }));
vi.mock("../nav-horizontal", () => ({
  default: () => <div>Horizontal navigation</div>,
}));
vi.mock("../config-navigation", () => ({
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

function mount(path = "/dashboard/develop") {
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

beforeEach(() => {
  h.width = 390;
  h.layout = "vertical";
  useSettingsOpen.setState({ settingOpen: false });
});
afterEach(cleanup);

describe("Future AGI pages below md: one 48px bar (shell contract 5)", () => {
  it("renders the single bar with hamburger and product switcher, not a Menu button", () => {
    mount("/dashboard/develop");
    const bar = screen.getByTestId("omega-mobile-bar");
    expect(getComputedStyle(bar).height).toBe("48px");
    expect(screen.queryByText("Menu")).not.toBeInTheDocument();
    expect(
      within(bar).getByRole("button", { name: "Open navigation" }),
    ).toBeVisible();
    expect(within(bar).getByTestId("omega-product-switcher")).toBeVisible();
    // The whole bar is the only header: no second row above the page.
    expect(document.querySelectorAll("header")).toHaveLength(0);
  });

  it("keeps the aria wiring and opens the drawer", async () => {
    mount("/dashboard/develop");
    const open = screen.getByRole("button", { name: "Open navigation" });
    expect(open).toHaveAttribute("aria-controls", "dashboard-navigation");
    expect(open).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(open);
    expect(
      (await screen.findAllByText("Primary navigation")).length,
    ).toBeGreaterThan(1);
    expect(
      screen.getByRole("button", { name: "Open navigation", hidden: true }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("main subtracts the 48px bar so the page does not overflow the viewport", () => {
    mount("/dashboard/develop");
    const main = screen.getByRole("main");
    // jsdom does not evaluate media queries: read the emotion rule text.
    const cls = [...main.classList].find((c) => c.startsWith("css-"));
    const rules = [...document.head.querySelectorAll("style")]
      .map((el) => el.textContent)
      .join("\n");
    const own = rules
      .split("}")
      .filter((r) => r.includes(`.${cls}`))
      .join("}");
    expect(own).toContain("calc(100dvh - 48px");
    expect(own).not.toContain("calc(100dvh - 40px");
  });

  it("renders no bar at md and above", () => {
    h.width = 1440;
    mount("/dashboard/develop");
    expect(screen.queryByTestId("omega-mobile-bar")).not.toBeInTheDocument();
  });
});
