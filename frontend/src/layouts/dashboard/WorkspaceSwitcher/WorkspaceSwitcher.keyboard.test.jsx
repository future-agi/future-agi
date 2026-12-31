import React from "react";
import userEvent from "@testing-library/user-event";
import { act, render, screen, waitFor, within } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useCreateOrganizationModal, useCreateWorkspaceModal } from "../states";
import WorkspaceSwitcher from "./WorkspaceSwitcher";

// The real menu, submenus and logout dialog, driven by keyboard. The submenus
// are portaled outside the menu's focus trap, so the tests also wait to see
// that focus is not pulled back out of them.

const h = vi.hoisted(() => ({
  post: vi.fn(() => new Promise(() => {})),
  signOut: vi.fn(),
  setTheme: vi.fn(),
  inviteForm: vi.fn(() => null),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: () =>
      Promise.resolve({
        data: {
          result: {
            organizations: [{ id: "org-1", name: "Org One", role: "Owner" }],
          },
        },
      }),
    post: h.post,
    defaults: { headers: { common: {} } },
  },
  endpoints: {
    workspaces: { switch: "/accounts/workspace/switch/" },
    organizations: { list: "/accounts/organizations/" },
  },
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [
      { id: "ws-a", name: "Workspace A", user_ws_role: "Workspace Admin" },
      { id: "ws-b", name: "Workspace B", user_ws_role: "Workspace Member" },
    ],
    fetchNextPage: vi.fn(),
    isPending: false,
    isFetchingNextPage: false,
    isError: false,
    isOrgUnavailable: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Workspace A",
    currentWorkspaceRole: "workspace_admin",
    wsLevel: 8,
    updateWorkspaceName: vi.fn(),
  }),
  readSessionOrgId: () => "org-1",
  readSessionWorkspace: () => ({ orgId: "org-1" }),
  writeSessionWorkspace: vi.fn(),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: "org-1",
    currentOrganizationName: "Org One",
    currentOrganizationRole: "Owner",
    switchOrganization: vi.fn(),
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    logout: vi.fn(),
    user: {
      name: "Ada Lovelace",
      email: "ada@example.com",
      ws_enabled: true,
      organization_role: "Owner",
    },
  }),
}));
vi.mock("src/auth/sign-out", () => ({ signOutToSignIn: h.signOut }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeMode: "light", onUpdate: h.setTheme }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/lazyWithRetry", () => ({
  default: () => Object.assign(h.inviteForm, { preload: vi.fn() }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("./CreateOrganizationModal", () => ({ default: () => null }));

const TRIGGER = "Workspace A, workspace menu";

// Longer than the focus trap's 50ms check and the 100ms hover-close delay.
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 200));
  });

async function openMenu() {
  const user = userEvent.setup();
  render(<WorkspaceSwitcher />);
  const trigger = screen.getByRole("button", { name: TRIGGER });
  await user.tab();
  await user.keyboard("{Enter}");
  const menu = (await screen.findByText("Log out")).closest(
    ".MuiPopover-paper",
  );
  await waitFor(() => expect(menu).toHaveFocus());
  const row = (name) => within(menu).getByRole("button", { name });
  return { user, trigger, menu, row };
}

const focus = (element) => act(() => element.focus());

const expectMenuClosed = () =>
  waitFor(() => expect(screen.queryByText("Log out")).toBeNull());

describe("WorkspaceSwitcher keyboard use", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.pushState({}, "", "/dashboard/develop");
    useCreateWorkspaceModal.setState({ open: false });
    useCreateOrganizationModal.setState({ open: false });
  });

  describe("trigger", () => {
    it.each([
      ["Enter", "{Enter}"],
      ["Space", " "],
    ])("is reached with Tab and opens the menu with %s", async (_, key) => {
      const user = userEvent.setup();
      render(<WorkspaceSwitcher />);
      const trigger = screen.getByRole("button", { name: TRIGGER });
      expect(trigger).toHaveAttribute("aria-haspopup", "menu");
      expect(trigger).toHaveAttribute("aria-expanded", "false");

      await user.tab();
      expect(trigger).toHaveFocus();
      await user.keyboard(key);

      expect(await screen.findByText("Log out")).toBeInTheDocument();
      expect(trigger).toHaveAttribute("aria-expanded", "true");
    });

    it("keeps the workspace in its name when the sidebar is collapsed", () => {
      render(<WorkspaceSwitcher collapsed />);
      expect(screen.queryByText("Workspace A")).toBeNull();
      expect(screen.getByRole("button", { name: TRIGGER })).toBeInTheDocument();
    });
  });

  describe("menu rows", () => {
    it("are all reached with Tab, in the order they are shown", async () => {
      const { user, row } = await openMenu();
      for (const name of [
        "Create workspace",
        "Workspace A",
        "Invite members",
        "Workspace settings",
        "Create organization",
        "Org One",
        "Organization settings",
        /Ada Lovelace/,
        "Theme",
        "Log out",
      ]) {
        await user.tab();
        expect(row(name)).toHaveFocus();
      }
    });

    it.each([
      ["Workspace settings", "/dashboard/settings/workspace/ws-a/general"],
      ["Organization settings", "/dashboard/settings/usage-summary"],
      [/Ada Lovelace/, "/dashboard/settings/profile-settings"],
    ])("%s opens its page with Enter", async (name, path) => {
      const { user, row } = await openMenu();
      focus(row(name));
      await user.keyboard("{Enter}");
      expect(window.location.pathname).toBe(path);
      await expectMenuClosed();
    });

    it.each([
      ["Create workspace", useCreateWorkspaceModal],
      ["Create organization", useCreateOrganizationModal],
    ])("%s opens its dialog with Space", async (name, store) => {
      const { user, row } = await openMenu();
      focus(row(name));
      await user.keyboard(" ");
      expect(store.getState().open).toBe(true);
      await expectMenuClosed();
    });

    it("Invite members opens the invite form with Enter", async () => {
      const { user, row } = await openMenu();
      focus(row("Invite members"));
      await user.keyboard("{Enter}");
      expect(h.inviteForm.mock.lastCall[0]).toMatchObject({
        openActionForm: { action: "invite-user" },
      });
      await expectMenuClosed();
    });

    it("Log out opens the confirm dialog, which signs out", async () => {
      const { user, row } = await openMenu();
      focus(row("Log out"));
      await user.keyboard("{Enter}");

      const dialog = await screen.findByRole("dialog", {
        name: "Are you sure you want to logout?",
      });
      await expectMenuClosed();
      expect(dialog.closest(".MuiDialog-root")).toContainElement(
        document.activeElement,
      );
      expect(h.signOut).not.toHaveBeenCalled();

      focus(within(dialog).getByRole("button", { name: "Logout" }));
      await user.keyboard("{Enter}");
      expect(h.signOut).toHaveBeenCalledTimes(1);
    });
  });

  describe("submenus", () => {
    it.each([
      ["Enter", (user) => user.keyboard("{Enter}")],
      ["Space", (user) => user.keyboard(" ")],
      ["ArrowRight", (user) => user.keyboard("{ArrowRight}")],
      ["a click", (user, row) => user.click(row)],
    ])(
      "%s on the workspace row moves focus into the list, and Escape steps back out",
      async (_, open) => {
        const { user, trigger, menu, row } = await openMenu();
        const workspaceRow = row("Workspace A");
        focus(workspaceRow);
        expect(workspaceRow).toHaveAttribute("aria-expanded", "false");
        await open(user, workspaceRow);

        const list = await screen.findByRole("group", { name: "Workspaces" });
        const current = within(list).getByRole("button", {
          name: "Workspace A",
        });
        await waitFor(() => expect(current).toHaveFocus());
        await settle();
        expect(current).toHaveFocus();
        expect(workspaceRow).toHaveAttribute("aria-expanded", "true");

        await user.keyboard("{Escape}");
        expect(workspaceRow).toHaveFocus();
        expect(screen.queryByRole("group", { name: "Workspaces" })).toBeNull();
        expect(menu).toBeInTheDocument();

        await user.keyboard("{Escape}");
        await expectMenuClosed();
        expect(trigger).toHaveFocus();
        expect(trigger).toHaveAttribute("aria-expanded", "false");
      },
    );

    it.each([
      ["Org One", "Organizations", "{Enter}"],
      ["Org One", "Organizations", "{ArrowRight}"],
      ["Theme", "Appearance", "{Enter}"],
      ["Theme", "Appearance", "{ArrowRight}"],
    ])("%s keeps focus in %s after %s", async (name, label, key) => {
      const { user, row } = await openMenu();
      focus(row(name));
      await user.keyboard(key);

      const list = await screen.findByRole("group", { name: label });
      await waitFor(() =>
        expect(list).toContainElement(document.activeElement),
      );
      await settle();
      expect(list).toContainElement(document.activeElement);

      await user.keyboard("{Escape}");
      expect(row(name)).toHaveFocus();
    });

    it("switches workspace with the arrow keys and Enter", async () => {
      const { user, row } = await openMenu();
      focus(row("Workspace A"));
      await user.keyboard("{Enter}");
      const list = await screen.findByRole("group", { name: "Workspaces" });
      await waitFor(() =>
        expect(list).toContainElement(document.activeElement),
      );

      await user.keyboard("{ArrowDown}{Enter}");

      expect(h.post).toHaveBeenCalledTimes(1);
      expect(h.post.mock.lastCall.slice(0, 2)).toEqual([
        "/accounts/workspace/switch/",
        { old_workspace_id: "ws-a", new_workspace_id: "ws-b" },
      ]);
    });

    it.each([
      ["Tab past the last item", "System", {}],
      ["Shift+Tab before the first item", "Light", { shift: true }],
    ])("%s returns to the row", async (_, option, tab) => {
      const { user, menu, row } = await openMenu();
      focus(row("Theme"));
      await user.keyboard("{Enter}");
      const list = await screen.findByRole("group", { name: "Appearance" });
      await waitFor(() =>
        expect(list).toContainElement(document.activeElement),
      );

      focus(within(list).getByRole("button", { name: option }));
      await user.tab(tab);

      expect(row("Theme")).toHaveFocus();
      expect(screen.queryByRole("group", { name: "Appearance" })).toBeNull();
      expect(menu).toBeInTheDocument();
    });
  });

  describe("submenus on a narrow screen", () => {
    const setNarrow = (narrow) =>
      window.matchMedia.mockImplementation((query) => ({
        matches: narrow && query.includes("max-width:639.95px"),
        media: query,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }));
    beforeEach(() => setNarrow(true));
    afterEach(() => setNarrow(false));

    // The sidebar is a drawer under the menu there. A list inside it would take
    // focus while the menu hides it.
    it.each([
      ["Workspace A", "Workspaces"],
      ["Org One", "Organizations"],
      ["Theme", "Appearance"],
    ])(
      "%s opens %s above the menu, not in the sidebar",
      async (name, label) => {
        const { user, trigger, menu, row } = await openMenu();
        focus(row(name));
        await user.keyboard("{Enter}");

        const list = await screen.findByRole("group", { name: label });
        await waitFor(() =>
          expect(list).toContainElement(document.activeElement),
        );
        const layer = list.parentElement;
        const menuLayer = menu.closest(".MuiPopover-root");
        expect(layer.parentElement).toBe(document.body);
        expect(trigger.parentElement).not.toContainElement(list);
        expect(Number(getComputedStyle(layer).zIndex)).toBeGreaterThan(
          Number(getComputedStyle(menuLayer).zIndex),
        );

        await user.keyboard("{Escape}");
        expect(row(name)).toHaveFocus();
        expect(menu).toBeInTheDocument();
      },
    );
  });

  describe("hover", () => {
    it.each([
      ["Workspace A", "Workspaces"],
      ["Org One", "Organizations"],
      ["Theme", "Appearance"],
    ])("on %s opens %s without moving focus", async (name, label) => {
      const { user, menu, row } = await openMenu();
      await user.hover(row(name));
      expect(
        await screen.findByRole("group", { name: label }),
      ).toBeInTheDocument();
      await settle();
      expect(menu).toHaveFocus();

      await user.unhover(row(name));
      await waitFor(() =>
        expect(screen.queryByRole("group", { name: label })).toBeNull(),
      );
    });

    it.each([
      ["Workspace A", "Workspaces"],
      ["Org One", "Organizations"],
      ["Theme", "Appearance"],
    ])("leaving %s keeps %s open when a key opened it", async (name, label) => {
      const { user, row } = await openMenu();
      focus(row(name));
      await user.keyboard("{Enter}");
      const list = await screen.findByRole("group", { name: label });

      await user.hover(row(name));
      await user.unhover(row(name));
      await settle();

      expect(list).toBeInTheDocument();
      expect(list).toContainElement(document.activeElement);
    });

    it("on another row hands focus back to the row that had it", async () => {
      const { user, row } = await openMenu();
      focus(row("Workspace A"));
      await user.keyboard("{Enter}");
      const list = await screen.findByRole("group", { name: "Workspaces" });
      await waitFor(() =>
        expect(list).toContainElement(document.activeElement),
      );

      await user.hover(row("Theme"));

      expect(
        await screen.findByRole("group", { name: "Appearance" }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("group", { name: "Workspaces" })).toBeNull();
      await settle();
      expect(row("Workspace A")).toHaveFocus();
    });
  });
});
