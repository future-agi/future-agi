import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import NavVertical from "src/layouts/dashboard/nav-vertical";
import NavMini from "src/layouts/dashboard/nav-mini";
import OmegaMobileBar from "../OmegaMobileBar";
import {
  rememberViewerRefusal,
  resetConsoleAccessForTests,
} from "../omega-access";
import { ShellTestProviders, ensureWebStorage } from "./test-providers";

const state = vi.hoisted(() => ({
  orgLevel: 1,
  wsLevel: 1,
  workspaceId: "ws-viewer",
  pathname: "/dashboard/observe",
  lgUp: true,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { role: "Viewer" } }),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: state.orgLevel }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: state.wsLevel,
    currentWorkspaceId: state.workspaceId,
  }),
}));

vi.mock("src/routes/hooks", () => ({
  usePathname: () => state.pathname,
}));

vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: () => state.lgUp,
}));

vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({
    themeLayout: "vertical",
    onUpdate: vi.fn(),
  }),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));

vi.mock("src/components/nav-section", () => ({
  NavSectionVertical: () => <div data-testid="nav-section-vertical" />,
  NavSectionMini: () => <div data-testid="nav-section-mini" />,
}));

vi.mock("src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher", () => ({
  default: () => <div data-testid="workspace-switcher" />,
}));

vi.mock("src/layouts/dashboard/config-navigation", () => ({
  useNavData: () => [],
  useNavUpgradeData: () => [],
  useNavSettingsData: () => [],
  useNavDashBoardData: () => [],
  useNavGatewayData: () => [],
  useWorkspaceSettingsNav: () => null,
}));

vi.mock("src/layouts/dashboard/states", () => ({
  useSettingsOpen: () => ({ settingOpen: false, setSettingOpen: vi.fn() }),
  syncSettingsOpen: vi.fn(),
}));

beforeEach(() => {
  ensureWebStorage();
  state.orgLevel = 1;
  state.wsLevel = 1;
  state.workspaceId = "ws-viewer";
  state.pathname = "/dashboard/observe";
  state.lgUp = true;
});

afterEach(() => {
  act(() => {
    resetConsoleAccessForTests();
  });
  cleanup();
});

const wrap = (ui) =>
  render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[state.pathname]}>{ui}</MemoryRouter>
    </ShellTestProviders>,
  );

describe("the menu over the page on a phone", () => {
  it("draws the cross of its close button", () => {
    state.lgUp = false;
    wrap(<NavVertical temporary openNav onCloseNav={vi.fn()} />);

    const close = screen.getByRole("button", { name: "Close navigation" });
    // NavVertical renders the custom close SVG asset verified by custom-icons.test.ts.
    expect(close.querySelector('[data-testid="svg-color"]')).not.toBeNull();
    expect(close.querySelector("[data-missing-icon]")).toBeNull();
  });
});

describe("dashboard navigation shells mount ProductSwitcher with Viewer explanation", () => {
  it("NavVertical renders ProductSwitcher showing 'Ask an admin for access' for a Viewer", async () => {
    wrap(<NavVertical openNav onCloseNav={vi.fn()} />);

    const trigger = screen.getByTestId("omega-product-switcher");
    await userEvent.click(trigger);

    const menu = screen.getByRole("menu", { name: "Products" });
    expect(
      within(menu).getByTestId("omega-product-detail-omega-console"),
    ).toHaveTextContent("Ask an admin for access");
    expect(screen.queryByTestId("omega-console-inbox-dot")).toBeNull();
  });

  it("NavVertical shows an Operator the same 'Ask an admin for access'", async () => {
    state.orgLevel = 3;
    state.wsLevel = 2;
    wrap(<NavVertical openNav onCloseNav={vi.fn()} />);

    await userEvent.click(screen.getByTestId("omega-product-switcher"));

    const menu = screen.getByRole("menu", { name: "Products" });
    expect(
      within(menu).getByTestId("omega-product-detail-omega-console"),
    ).toHaveTextContent("Ask an admin for access");
  });

  it("NavMini renders collapsed ProductSwitcher showing 'Ask an admin for access' after exchange refusal", async () => {
    state.orgLevel = 3;
    state.wsLevel = 3;
    wrap(<NavMini />);
    act(() => rememberViewerRefusal("ws-viewer"));

    const trigger = screen.getByTestId("omega-product-switcher");
    await userEvent.click(trigger);

    const menu = screen.getByRole("menu", { name: "Products" });
    expect(
      within(menu).getByTestId("omega-product-detail-omega-console"),
    ).toHaveTextContent("Ask an admin for access");
  });

  it("OmegaMobileBar renders ProductSwitcher showing 'Ask an admin for access' for a Viewer on mobile", async () => {
    wrap(<OmegaMobileBar onOpenNav={vi.fn()} navOpen={false} />);

    const bar = screen.getByTestId("omega-mobile-bar");
    await userEvent.click(within(bar).getByTestId("omega-product-switcher"));

    const menu = screen.getByRole("menu", { name: "Products" });
    expect(
      within(menu).getByTestId("omega-product-detail-omega-console"),
    ).toHaveTextContent("Ask an admin for access");
  });
});
