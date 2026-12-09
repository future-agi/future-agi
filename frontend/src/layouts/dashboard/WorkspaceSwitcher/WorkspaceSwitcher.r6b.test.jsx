import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  createEvent,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import WorkspaceSwitcher from "./WorkspaceSwitcher";

// Workspace menu keyboard path: search is the first stop in a searchable
// list, typing on a row goes to the search, picking a workspace keeps focus
// in the menu and the switch stays in the product the person is in.
const h = vi.hoisted(() => ({
  workspaces: [],
  organizations: [],
  wsRole: "workspace_admin",
  orgRole: "Owner",
  orgLevel: 8,
  prototype: false,
  fetchNextPage: vi.fn(),
  workspacesFailed: false,
  orgUnavailable: false,
  refetchWorkspaces: vi.fn(),
  switchWorkspace: vi.fn(),
  switchOrganization: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: h.orgUnavailable ? null : "o1",
    currentOrganizationDisplayName: "Acme",
    currentOrganizationRole: h.orgRole,
    orgLevel: h.orgLevel,
    switchOrganization: h.switchOrganization,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "w1",
    currentWorkspaceDisplayName: "Workspace 1",
    currentWorkspaceRole: h.wsRole,
    switchWorkspace: h.switchWorkspace,
    updateWorkspaceName: vi.fn(),
  }),
}));
vi.mock("./workspaceChoice", () => ({
  requestWorkspaceChoice: (id, previousId, landing) =>
    h.switchWorkspace(id, previousId, landing),
  applyWorkspaceChoice: vi.fn(),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: h.workspaces,
    fetchNextPage: h.fetchNextPage,
    isPending: false,
    isFetchingNextPage: false,
    isError: h.workspacesFailed || h.orgUnavailable,
    isOrgUnavailable: h.orgUnavailable,
    refetch: h.refetchWorkspaces,
  }),
}));
vi.mock("@tanstack/react-query", () => ({
  useQuery: () => ({
    data: { data: { organizations: h.organizations } },
    isPending: false,
  }),
  useMutation: ({ mutationFn }) => ({ mutate: mutationFn, isPending: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      name: "Pat",
      email: "pat@example.com",
      ws_enabled: true,
      organization_role: "Owner",
      can_create_organization: true,
    },
    logout: vi.fn(),
  }),
}));
vi.mock("src/auth/sign-out", () => ({ signOutToSignIn: vi.fn() }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeMode: "light", onUpdate: vi.fn() }),
}));
vi.mock("src/utils/axios", () => ({
  default: {},
  endpoints: { organizations: { list: "/organizations" } },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => h.prototype,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true, isSuccess: true }),
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/pages/dashboard/settings/UserManagementV2/AllActionForm", () => ({
  default: () => null,
}));
vi.mock("./CreateOrganizationModal", () => ({ default: () => null }));

const many = (n, extra = () => ({})) =>
  Array.from({ length: n }, (_, i) => ({
    id: `w${i + 1}`,
    name: `Workspace ${i + 1}`,
    ...extra(i),
  }));
const manyOrgs = (n, extra = () => ({})) =>
  Array.from({ length: n }, (_, i) => ({
    id: i === 0 ? "o1" : `o${i + 1}`,
    name: i === 0 ? "Acme" : `Org ${i + 1}`,
    ...extra(i),
  }));

function mount(path = "/dashboard/gateway/keys") {
  render(
    <MemoryRouter initialEntries={[path]}>
      <WorkspaceSwitcher />
    </MemoryRouter>,
  );
}
async function open() {
  const trigger = screen.getByRole("button", { name: "Switch workspace" });
  trigger.focus();
  await userEvent.keyboard("{Enter}");
  return trigger;
}
const menu = () =>
  screen.getByRole("dialog", { name: "Workspace and account" });

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  h.workspaces = many(12);
  h.workspacesFailed = false;
  h.orgUnavailable = false;
  h.refetchWorkspaces.mockReset();
  h.organizations = manyOrgs(2);
  h.wsRole = "workspace_admin";
  h.orgRole = "Owner";
  h.orgLevel = 8;
  h.prototype = false;
  h.switchWorkspace.mockResolvedValue(undefined);
  window.matchMedia = undefined;
});
afterEach(cleanup);

describe("workspace menu keyboard path", () => {
  it("first ArrowDown after opening lands on the current workspace, not the + create button", async () => {
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}");
    expect(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    ).toHaveFocus();
  });

  it("ArrowRight on the workspace row puts focus in the search, so typing filters", async () => {
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const list = await screen.findByRole("group", { name: "Workspaces" });
    const search = within(list).getByRole("textbox", {
      name: "Search workspaces",
    });
    await waitFor(() => expect(search).toHaveFocus());
    await userEvent.keyboard("workspace 12");
    expect(search).toHaveValue("workspace 12");
    expect(
      within(list).getByRole("button", { name: "Workspace 12" }),
    ).toBeInTheDocument();
    expect(
      within(list).queryByRole("button", { name: "Workspace 2" }),
    ).toBeNull();
  });

  it("typing while a workspace row has focus goes to the search", async () => {
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const list = await screen.findByRole("group", { name: "Workspaces" });
    const search = within(list).getByRole("textbox", {
      name: "Search workspaces",
    });
    await waitFor(() => expect(search).toHaveFocus());
    await userEvent.keyboard("{ArrowDown}{ArrowDown}");
    expect(
      within(list).getByRole("button", { name: "Workspace 2" }),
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
  });

  it("with no search box, ArrowRight still focuses the first workspace", async () => {
    h.workspaces = many(3);
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const list = await screen.findByRole("group", { name: "Workspaces" });
    await waitFor(() =>
      expect(
        within(list).getByRole("button", { name: "Workspace 1" }),
      ).toHaveFocus(),
    );
  });

  it("does not retry or paginate when the workspace list has no organization scope", async () => {
    h.orgUnavailable = true;
    h.workspaces = undefined;
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const group = await screen.findByRole("group", { name: "Workspaces" });
    const alert = within(group).getByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load workspaces.");
    expect(
      within(group).queryByRole("button", { name: "Try again" }),
    ).toBeNull();

    // The scroll position can change when an already-loaded list is cleared.
    const scrollPane = alert.parentElement.parentElement;
    Object.defineProperties(scrollPane, {
      clientHeight: { value: 100 },
      scrollHeight: { value: 100 },
    });
    fireEvent.scroll(scrollPane);
    expect(h.fetchNextPage).not.toHaveBeenCalled();
    expect(h.refetchWorkspaces).not.toHaveBeenCalled();
  });

  async function startWorkspaceRetry() {
    h.workspaces = undefined;
    h.workspacesFailed = true;
    let finish;
    h.refetchWorkspaces.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const group = screen.getByRole("group", { name: "Workspaces" });
    await waitFor(() =>
      expect(
        within(group).getByRole("button", { name: "Try again" }),
      ).toHaveFocus(),
    );
    await userEvent.keyboard("{Enter}");
    expect(h.refetchWorkspaces).toHaveBeenCalledTimes(1);
    return {
      group,
      recover: async (count) => {
        h.workspacesFailed = false;
        h.workspaces = many(count);
        await act(async () => finish());
      },
    };
  }

  it.each([
    [12, "textbox", "Search workspaces", "Workspace 1"],
    [3, "button", "Workspace 1", "Workspace 2"],
    [0, "group", "Workspaces", "Create workspace"],
  ])(
    "keeps keyboard navigation in the flyout when retry returns %i workspaces",
    async (count, role, focusName, nextName) => {
      const { group, recover } = await startWorkspaceRetry();
      await recover(count);
      const focusTarget =
        role === "group"
          ? group
          : within(group).getByRole(role, { name: focusName });
      expect(focusTarget).toHaveFocus();
      await userEvent.keyboard("{ArrowDown}");
      expect(
        within(group).getByRole("button", { name: nextName }),
      ).toHaveFocus();
      await userEvent.keyboard("{Escape}");
      expect(group).not.toBeInTheDocument();
      expect(
        within(menu()).getByRole("button", { name: "Workspace 1" }),
      ).toHaveFocus();
    },
  );

  it("does not move focus when the user leaves Retry before recovery", async () => {
    const { group, recover } = await startWorkspaceRetry();
    await userEvent.keyboard("{ArrowDown}");
    const create = within(group).getByRole("button", {
      name: "Create workspace",
    });
    expect(create).toHaveFocus();
    await recover(12);
    expect(
      within(group).getByRole("textbox", { name: "Search workspaces" }),
    ).toBeVisible();
    expect(create).toHaveFocus();
  });

  it("Enter on a result keeps focus in the menu instead of dropping it to the page", async () => {
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const list = await screen.findByRole("group", { name: "Workspaces" });
    await waitFor(() =>
      expect(
        within(list).getByRole("textbox", { name: "Search workspaces" }),
      ).toHaveFocus(),
    );
    await userEvent.keyboard("workspace 5{ArrowDown}");
    expect(
      within(list).getByRole("button", { name: "Workspace 5" }),
    ).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(h.switchWorkspace).toHaveBeenCalledTimes(1);
    expect(document.activeElement).not.toBe(document.body);
    expect(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    ).toHaveFocus();
  });

  it("after the page reloads into the new workspace, focus returns to the Switch workspace trigger", async () => {
    mount();
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const list = await screen.findByRole("group", { name: "Workspaces" });
    await userEvent.click(
      within(list).getByRole("button", { name: "Workspace 4" }),
    );
    cleanup();
    // The switch reloads the page: a fresh mount.
    mount();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Switch workspace" }),
      ).toHaveFocus(),
    );
    cleanup();
    mount();
    expect(
      screen.getByRole("button", { name: "Switch workspace" }),
    ).not.toHaveFocus();
  });
});

describe("workspace and account touch submenus", () => {
  function tap(row) {
    const click = createEvent.click(row);
    Object.defineProperty(click, "pointerType", { value: "touch" });
    fireEvent(row, click);
  }

  it.each([
    [640, 512, "top-start"],
    [568, 456, "top-start"],
    [844, 512, "bottom-start"],
  ])(
    "fits all three touch theme choices at 390 × %i",
    async (height, top, placement) => {
      // jsdom has no layout. Supply the viewport, trigger and flyout sizes so
      // Popper runs its real placement logic with three 44 px touch rows.
      window.matchMedia = (query) => ({
        matches: /max-width:639\.95px/.test(query),
        addEventListener: () => {},
        addListener: () => {},
        removeEventListener: () => {},
        removeListener: () => {},
      });
      const rect = HTMLElement.prototype.getBoundingClientRect;
      const offsetWidth = Object.getOwnPropertyDescriptor(
        HTMLElement.prototype,
        "offsetWidth",
      ).get;
      const offsetHeight = Object.getOwnPropertyDescriptor(
        HTMLElement.prototype,
        "offsetHeight",
      ).get;
      const mocks = [
        vi
          .spyOn(document.documentElement, "clientWidth", "get")
          .mockReturnValue(390),
        vi
          .spyOn(document.documentElement, "clientHeight", "get")
          .mockReturnValue(height),
        vi
          .spyOn(HTMLElement.prototype, "getBoundingClientRect")
          .mockImplementation(function () {
            return this.textContent === "Theme" && this.tagName === "BUTTON"
              ? new DOMRect(24, top, 342, 44)
              : rect.call(this);
          }),
        vi
          .spyOn(HTMLElement.prototype, "offsetWidth", "get")
          .mockImplementation(function () {
            return this.getAttribute("role") === "tooltip"
              ? 358
              : offsetWidth.call(this);
          }),
        vi
          .spyOn(HTMLElement.prototype, "offsetHeight", "get")
          .mockImplementation(function () {
            return this.getAttribute("role") === "tooltip"
              ? 150
              : offsetHeight.call(this);
          }),
      ];

      try {
        mount();
        await open();
        const theme = within(menu()).getByRole("button", { name: "Theme" });
        tap(theme);
        const appearance = screen.getByRole("group", { name: "Appearance" });
        await waitFor(() =>
          expect(appearance.parentElement).toHaveAttribute(
            "data-popper-placement",
            placement,
          ),
        );
        tap(within(appearance).getByRole("button", { name: "System" }));
        expect(theme).toHaveFocus();
        expect(
          screen.queryByRole("group", { name: "Appearance" }),
        ).not.toBeInTheDocument();
      } finally {
        mocks.forEach((mock) => mock.mockRestore());
      }
    },
  );

  it.each([
    ["Workspace 1", "Workspaces"],
    ["Acme", "Organizations"],
    ["Theme", "Appearance"],
  ])(
    "keeps %s open after a tap until the row is tapped again",
    async (name, label) => {
      mount();
      await open();
      const row = within(menu()).getByRole("button", { name });

      // Chromium dispatches compatibility mouse events around a touch click.
      // In the phone drawer the mouse can leave as the Popper settles.
      fireEvent.mouseOver(row);
      tap(row);
      expect(screen.getByRole("group", { name: label })).toBeVisible();

      vi.useFakeTimers();
      try {
        fireEvent.mouseOut(row, { relatedTarget: document.body });
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.getByRole("group", { name: label })).toBeVisible();
        act(() => vi.advanceTimersByTime(2000));
        expect(screen.getByRole("group", { name: label })).toBeVisible();
      } finally {
        vi.useRealTimers();
      }

      tap(row);
      expect(row).toHaveAttribute("aria-expanded", "false");
      expect(
        screen.queryByRole("group", { name: label }),
      ).not.toBeInTheDocument();
    },
  );
});

describe("workspace switch stays in the current product", () => {
  async function pick(path) {
    mount(path);
    await open();
    await userEvent.keyboard("{ArrowDown}{ArrowRight}");
    const list = await screen.findByRole("group", { name: "Workspaces" });
    await userEvent.click(
      within(list).getByRole("button", { name: "Workspace 3" }),
    );
  }

  it("a switch made from a Gateway page lands on the Gateway home", async () => {
    await pick("/dashboard/gateway/keys");
    expect(h.switchWorkspace).toHaveBeenCalledWith(
      "w3",
      "w1",
      "/dashboard/gateway",
    );
  });

  it("a switch made from a Future AGI page keeps the Future AGI landing", async () => {
    await pick("/dashboard/observe");
    expect(h.switchWorkspace).toHaveBeenCalledWith(
      "w3",
      "w1",
      "/dashboard/develop",
    );
  });
});
