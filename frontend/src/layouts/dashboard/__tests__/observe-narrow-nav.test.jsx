/* eslint-disable react/prop-types */
// Observe at phone width: the dashboard shell (the layout every
// /dashboard/observe route renders in, routes/sections/dashboard.jsx) folds
// the side nav away below md and opens it as a drawer from the 48px bar.
// The breakpoints are the real theme ones, read through a matchMedia that
// answers for the window width under test (no useResponsive mock).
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
import { Link, MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import DashboardLayout from "../index";
import { useSettingsOpen } from "../states";

const h = vi.hoisted(() => ({ width: 390, layout: "vertical" }));

vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: h.layout, onUpdate: () => {} }),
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
vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
// Each nav section renders one real router link, so picking it navigates.
vi.mock("src/components/nav-section", () => ({
  NavSectionVertical: ({ label }) =>
    label === "Main" ? (
      <Link to="/dashboard/observe/p-2/llm-tracing">Other project</Link>
    ) : null,
}));
vi.mock("src/sections/omega/shell/NavBrandRow", () => ({
  default: () => <div>Brand</div>,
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
  useNavGatewayData: () => [],
}));

// Answers (min-width:…) / (max-width:…) queries for the width under test.
function matchMediaAt(width) {
  return (query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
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

let location;
function LocationProbe() {
  location = useLocation();
  return null;
}

function mount(path) {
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
              <div>Observe page</div>
              <LocationProbe />
            </DashboardLayout>
          </HelmetProvider>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

const realMatchMedia = window.matchMedia;
beforeEach(() => {
  h.width = 390;
  h.layout = "vertical";
  window.matchMedia = matchMediaAt(h.width);
  useSettingsOpen.setState({ settingOpen: false });
});
afterEach(() => {
  cleanup();
  window.matchMedia = realMatchMedia;
});

const at = (width) => {
  h.width = width;
  window.matchMedia = matchMediaAt(width);
};

const OBSERVE_PAGES = [
  "/dashboard/observe",
  "/dashboard/observe/p-1/llm-tracing",
  "/dashboard/observe/p-1/trace/t-1",
];

describe("Observe below md (390 px): the side nav folds into a drawer", () => {
  it.each(
    OBSERVE_PAGES.flatMap((path) =>
      ["vertical", "mini", "horizontal"].map((layout) => [path, layout]),
    ),
  )(
    "%s (%s layout) shows no side nav, only the menu button",
    (path, layout) => {
      h.layout = layout;
      mount(path);
      expect(screen.getByText("Observe page")).toBeInTheDocument();
      expect(
        screen.queryByRole("complementary", { name: "Sidebar" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("navigation", { name: "Main navigation" }),
      ).not.toBeInTheDocument();
      expect(screen.queryByText("Mini navigation")).not.toBeInTheDocument();
      expect(
        screen.queryByText("Horizontal navigation"),
      ).not.toBeInTheDocument();
      const bar = screen.getByTestId("omega-mobile-bar");
      const open = within(bar).getByRole("button", { name: "Open navigation" });
      expect(open).toBeVisible();
      expect(open).toHaveAttribute("aria-expanded", "false");
    },
  );

  it.each(OBSERVE_PAGES)(
    "%s: the menu button opens the nav drawer and picking an item closes it",
    async (path) => {
      const user = userEvent.setup();
      mount(path);
      await user.click(screen.getByRole("button", { name: "Open navigation" }));
      const nav = await screen.findByRole("navigation", {
        name: "Main navigation",
      });
      expect(nav.closest(".MuiDrawer-root")).not.toBeNull();
      expect(
        screen.getByRole("button", { name: "Open navigation", hidden: true }),
      ).toHaveAttribute("aria-expanded", "true");

      await user.click(
        within(nav).getByRole("link", { name: "Other project" }),
      );
      expect(location.pathname).toBe("/dashboard/observe/p-2/llm-tracing");
      await waitFor(() =>
        expect(
          screen.queryByRole("navigation", { name: "Main navigation" }),
        ).not.toBeInTheDocument(),
      );
      expect(
        screen.getByRole("button", { name: "Open navigation" }),
      ).toHaveAttribute("aria-expanded", "false");
    },
  );
});

describe("Observe at md and above: the side nav stays", () => {
  it.each(OBSERVE_PAGES.flatMap((p) => [900, 1440].map((w) => [p, w])))(
    "%s at %i px keeps the persistent side nav and no menu button",
    (path, width) => {
      at(width);
      mount(path);
      const aside = screen.getByRole("complementary", { name: "Sidebar" });
      expect(
        within(aside).getByRole("navigation", { name: "Main navigation" }),
      ).toBeInTheDocument();
      expect(aside.closest(".MuiDrawer-root")).toBeNull();
      expect(screen.queryByTestId("omega-mobile-bar")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Open navigation" }),
      ).not.toBeInTheDocument();
    },
  );

  it.each(OBSERVE_PAGES)(
    "%s keeps the mini nav at 1440 px in the mini layout",
    (path) => {
      at(1440);
      h.layout = "mini";
      mount(path);
      expect(screen.getByText("Mini navigation")).toBeInTheDocument();
      expect(screen.queryByTestId("omega-mobile-bar")).not.toBeInTheDocument();
    },
  );
});
