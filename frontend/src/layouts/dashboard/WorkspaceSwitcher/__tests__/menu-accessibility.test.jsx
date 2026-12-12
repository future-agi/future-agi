import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import WorkspaceSwitcher from "../WorkspaceSwitcher";
import ThemeSelector from "../ThemeSelector";
import { SwitcherRow } from "../SwitcherList";

const h = vi.hoisted(() => ({ narrow: false }));
const user = {
  ws_enabled: true,
  name: "Workspace Owner",
  email: "workspace-owner@example.com",
};

vi.mock("@mui/material", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useMediaQuery: () => h.narrow };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user, logout: vi.fn() }),
}));
vi.mock("src/auth/sign-out", () => ({ signOutToSignIn: vi.fn() }));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "workspace-id",
    currentWorkspaceDisplayName: "Default Workspace",
    currentWorkspaceRole: "Owner",
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationDisplayName: "Default Organization",
    currentOrganizationRole: "Owner",
  }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => false,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false, isSuccess: true }),
}));
vi.mock("react-router", () => ({
  useLocation: () => ({ pathname: "/dashboard/develop" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("../../states", () => ({
  useSettingsOpen: { setState: vi.fn() },
  useCreateWorkspaceModal: { getState: () => ({ setOpen: vi.fn() }) },
  useCreateOrganizationModal: { getState: () => ({ setOpen: vi.fn() }) },
}));
vi.mock("../SelectWorkspace", () => ({
  default: React.forwardRef(function SelectWorkspaceStub() {
    return null;
  }),
}));
vi.mock("../SelectOrganization", () => ({
  default: React.forwardRef(function SelectOrganizationStub() {
    return null;
  }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("src/components/custom-dialog", () => ({ ConfirmDialog: () => null }));
vi.mock("src/pages/dashboard/settings/UserManagementV2/AllActionForm", () => ({
  default: () => null,
}));
vi.mock("../CreateOrganizationModal", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeMode: "light", onUpdate: vi.fn() }),
}));
vi.mock("../SwitcherSubmenu", () => ({
  default: ({ children }) => <>{children(vi.fn())}</>,
}));

afterEach(cleanup);

function openMenu() {
  render(<WorkspaceSwitcher />);
  fireEvent.click(screen.getByTestId("workspace-switcher"));
  return screen.getByRole("dialog", { name: "Workspace and account" });
}

// JSDOM does not apply media queries when computing styles.
function narrowStyles(element, property) {
  return Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules))
    .filter((rule) => rule.media?.mediaText === "(max-width:639.95px)")
    .flatMap((rule) => Array.from(rule.cssRules))
    .filter((rule) => element.matches(rule.selectorText))
    .map((rule) => rule.style.getPropertyValue(property));
}

describe("workspace switcher menu", () => {
  it("keeps the full desktop workspace name and email available on hover", () => {
    h.narrow = false;

    const menu = openMenu();

    expect(within(menu).getByText("Default Workspace")).toHaveAttribute(
      "title",
      "Default Workspace",
    );
    expect(
      within(menu).getByText("workspace-owner@example.com"),
    ).toHaveAttribute("title", "workspace-owner@example.com");
  });

  it("raises menu rows for narrow screens", () => {
    h.narrow = true;

    const menu = openMenu();

    expect(menu).toHaveStyle({ width: "calc(100vw - 32px)" });
    for (const name of ["Default Workspace", "Workspace settings"]) {
      const row = within(menu).getByRole("button", { name });
      expect(row).toHaveStyle({ height: "32px" });
      expect(narrowStyles(row, "height")).toContain("44px");
    }
    const account = within(menu).getByRole("button", {
      name: /workspace-owner@example.com/,
    });
    expect(narrowStyles(account, "min-height")).toContain("44px");

    const list = render(<SwitcherRow name="Another workspace" role="Member" />);
    const option = within(list.container).getByRole("button", {
      name: "Another workspace",
    });
    expect(narrowStyles(option, "height")).toContain("44px");
  });

  it("aligns appearance choices with their icons", () => {
    render(<ThemeSelector open setOpen={vi.fn()} />);

    for (const name of ["Light", "Dark", "System"]) {
      const row = screen.getByRole("button", { name });
      expect(row).toHaveStyle({ textAlign: "left" });
      expect(narrowStyles(row, "height")).toContain("44px");
    }
  });
});
