// The phone menu is a touch drawer: every row in it is a 44 px tap target.
// The desktop sidebar keeps its dense 24 px rows.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import NavVertical from "../nav-vertical";

const state = vi.hoisted(() => ({
  pathname: "/dashboard/develop",
  width: 390,
}));
vi.mock("src/routes/hooks", () => ({ usePathname: () => state.pathname }));
vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: (_query, breakpoint) =>
    state.width >= { xs: 0, md: 900, lg: 1200 }[breakpoint],
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { role: "Owner" } }),
}));
vi.mock("src/components/logo", () => ({ default: () => <span>App</span> }));
vi.mock("src/sections/omega/shell/NavBrandRow", () => ({
  default: () => <span>App</span>,
}));
vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("../WorkspaceSwitcher/WorkspaceSwitcher", () => ({
  default: () => <button type="button">Workspace</button>,
}));
vi.mock("../useShellNavData", () => ({
  useShellNavData: () => [
    {
      subheader: "Build",
      items: [
        { title: "Datasets", path: "/dashboard/develop" },
        { title: "Leaderboards", path: "/dashboard/leaderboards" },
      ],
    },
    {
      subheader: "Observe",
      items: [{ title: "Tracing", path: "/dashboard/observe" }],
    },
  ],
}));
vi.mock("../config-navigation", () => ({
  useNavData: () => [],
  useNavUpgradeData: () => [],
  useNavSettingsData: () => [],
  useNavDashBoardData: () => [
    { items: [{ title: "Home", path: "/dashboard/home" }] },
  ],
  useWorkspaceSettingsNav: () => null,
  useNavGatewayData: () => [],
}));
vi.mock("../states", () => ({
  syncSettingsOpen: () => {},
  useSettingsOpen: () => ({ settingOpen: false, setSettingOpen: () => {} }),
}));

const wrap = (node) => (
  <MemoryRouter initialEntries={[state.pathname]}>
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      {node}
    </ThemeProvider>
  </MemoryRouter>
);

const ROWS = ["Home", "Datasets", "Leaderboards", "Tracing"];

const rowLink = (name) =>
  within(screen.getByRole("navigation", { name: "Main navigation" })).getByRole(
    "link",
    { name },
  );

beforeEach(() => {
  state.pathname = "/dashboard/develop";
  state.width = 390;
});
afterEach(cleanup);

describe("phone menu drawer rows", () => {
  it.each(ROWS)("%s is a 44 px tap target at 390 px", (name) => {
    render(wrap(<NavVertical openNav onCloseNav={vi.fn()} />));
    const link = rowLink(name);
    expect(getComputedStyle(link).height).toBe("44px");
    expect(getComputedStyle(link).minHeight).toBe("44px");
    // The row inside the link fills it, so the whole height takes the tap.
    const row = link.querySelector(".MuiListItemButton-root");
    expect(row).not.toBeNull();
    expect(getComputedStyle(row).minHeight).toBe("44px");
  });

  it.each(ROWS)(
    "%s keeps the dense 24 px row in the desktop sidebar",
    (name) => {
      state.width = 1440;
      render(wrap(<NavVertical openNav={false} onCloseNav={vi.fn()} />));
      const link = rowLink(name);
      expect(getComputedStyle(link).height).toBe("24px");
      expect(getComputedStyle(link).minHeight).toBe("24px");
    },
  );
});
