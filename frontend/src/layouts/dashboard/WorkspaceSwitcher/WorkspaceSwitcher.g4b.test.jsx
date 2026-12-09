import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import WorkspaceSwitcher from "./WorkspaceSwitcher";

// G-4 shell contract sections 3, 4 and 5: role at the right of the current
// workspace and organization rows, 32px one-line rows, a check on the current
// item, a search box above 8 items, arrow keys inside the open menu, sentence
// case words and a full-width menu below 640px.
const h = vi.hoisted(() => ({
  workspaces: [],
  organizations: [],
  wsRole: "workspace_admin",
  orgRole: "Owner",
  orgLevel: 8,
  prototype: false,
  fetchNextPage: vi.fn(),
  switchWorkspace: vi.fn(),
  switchOrganization: vi.fn(),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "o1",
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
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: h.workspaces,
    fetchNextPage: h.fetchNextPage,
    isPending: false,
    isFetchingNextPage: false,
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

function mount() {
  render(
    <MemoryRouter initialEntries={["/dashboard/gateway/models"]}>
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
// Children without MUI's touch-ripple span, which is always last.
const kids = (el) =>
  Array.from(el.children).filter(
    (c) => !c.classList.contains("MuiTouchRipple-root"),
  );
const menu = () =>
  screen.getByRole("dialog", { name: "Workspace and account" });

beforeEach(() => {
  vi.clearAllMocks();
  h.workspaces = many(2);
  h.organizations = manyOrgs(2);
  h.wsRole = "workspace_admin";
  h.orgRole = "Owner";
  h.orgLevel = 8;
  h.prototype = false;
  window.matchMedia = undefined;
});
afterEach(cleanup);

describe("G-4b role on the current rows", () => {
  it("shows the workspace and organization role in sentence case, 12px, in the main menu", async () => {
    mount();
    await open();
    const ws = within(menu()).getByRole("button", { name: "Workspace 1" });
    const org = within(menu()).getByRole("button", { name: "Acme" });
    const wsRole = within(ws).getByText("Admin");
    const orgRole = within(org).getByText("Owner");
    expect(wsRole).toHaveStyle({ fontSize: "12px" });
    expect(orgRole).toHaveStyle({ fontSize: "12px" });
    // before the chevron: the chevron is the last child of the row
    const parts = kids(ws);
    expect(parts[parts.length - 1]).toHaveAttribute(
      "data-icon",
      "solar:alt-arrow-right-linear",
    );
    expect(parts[parts.length - 2]).toBe(wsRole);
  });

  it("omits the role when it is unknown and never prints a raw role id", async () => {
    h.wsRole = null;
    h.orgRole = "";
    mount();
    await open();
    const ws = within(menu()).getByRole("button", { name: "Workspace 1" });
    expect(ws.textContent).toBe("WWorkspace 1");
  });

  it("normalises a raw workspace role id to a readable one", async () => {
    h.wsRole = "workspace_member";
    mount();
    await open();
    const ws = within(menu()).getByRole("button", { name: "Workspace 1" });
    expect(within(ws).getByText("Member")).toBeInTheDocument();
    expect(menu()).not.toHaveTextContent("workspace_member");
  });

  it("shows a role in the submenu lists only when the item carries one", async () => {
    h.workspaces = [
      { id: "w1", name: "Workspace 1", user_ws_role: "Workspace Admin" },
      { id: "w2", name: "Workspace 2", user_ws_role: null },
      { id: "w3", name: "Workspace 3" },
    ];
    h.organizations = [
      { id: "o1", name: "Acme", role: "Owner" },
      { id: "o2", name: "Org 2" },
    ];
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    expect(
      within(
        within(list).getByRole("button", { name: "Workspace 1" }),
      ).getByText("Admin"),
    ).toBeInTheDocument();
    expect(list).not.toHaveTextContent("Workspace Admin");
    expect(
      within(
        within(list).getByRole("button", { name: "Workspace 2" }),
      ).queryByText(/Admin|Member|Owner|Viewer/),
    ).toBeNull();
    expect(
      within(
        within(list).getByRole("button", { name: "Workspace 3" }),
      ).queryByText(/Admin|Member|Owner|Viewer/),
    ).toBeNull();

    await userEvent.click(within(menu()).getByRole("button", { name: "Acme" }));
    const orgs = await screen.findByRole("group", { name: "Organizations" });
    expect(
      within(within(orgs).getByRole("button", { name: "Acme" })).getByText(
        "Owner",
      ),
    ).toBeInTheDocument();
    expect(
      within(within(orgs).getByRole("button", { name: "Org 2" })).queryByText(
        /Admin|Member|Owner|Viewer/,
      ),
    ).toBeNull();
  });
});

describe("G-4b row sizes and the current item", () => {
  it("keeps every one-line main-menu row 32px high with 13px text", async () => {
    mount();
    await open();
    for (const name of [
      "Workspace settings",
      "Organization settings",
      "Theme",
      "Log out",
      "Workspace 1",
      "Acme",
    ]) {
      const row = within(menu()).getByRole("button", { name });
      expect(row, name).toHaveStyle({ height: "32px" });
    }
    expect(within(menu()).getByText("Log out")).toHaveStyle({
      fontSize: "13px",
    });
    expect(within(menu()).getByText("Workspace settings")).toHaveStyle({
      fontSize: "13px",
    });
    expect(within(menu()).getByText("Workspace 1")).toHaveStyle({
      fontSize: "13px",
    });
  });

  it("fills the current workspace and organization row and puts a 16px primary check at the right", async () => {
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    const current = within(list).getByRole("button", { name: "Workspace 1" });
    const other = within(list).getByRole("button", { name: "Workspace 2" });
    expect(current).toHaveStyle({ height: "32px" });
    expect(other).toHaveStyle({ height: "32px" });
    expect(within(current).getByText("Workspace 1")).toHaveStyle({
      fontSize: "13px",
    });
    const check = current.querySelector('[data-icon="solar:check-linear"]');
    expect(check).not.toBeNull();
    expect(kids(current).pop()).toBe(check);
    expect(other.querySelector('[data-icon="solar:check-linear"]')).toBeNull();
    expect(getComputedStyle(current).backgroundColor).not.toBe(
      getComputedStyle(other).backgroundColor,
    );

    await userEvent.click(within(menu()).getByRole("button", { name: "Acme" }));
    const orgs = await screen.findByRole("group", { name: "Organizations" });
    const cur = within(orgs).getByRole("button", { name: "Acme" });
    expect(cur).toHaveStyle({ height: "32px" });
    expect(kids(cur).pop()).toBe(
      cur.querySelector('[data-icon="solar:check-linear"]'),
    );
    expect(
      within(orgs)
        .getByRole("button", { name: "Org 2" })
        .querySelector('[data-icon="solar:check-linear"]'),
    ).toBeNull();
  });
});

describe("G-4b words", () => {
  it("uses sentence case for the create buttons", async () => {
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    expect(
      within(list).getByRole("button", { name: "Create workspace" }),
    ).toHaveTextContent(/^Create workspace$/);
    await userEvent.click(within(menu()).getByRole("button", { name: "Acme" }));
    const orgs = await screen.findByRole("group", { name: "Organizations" });
    expect(
      within(orgs).getByRole("button", { name: "Create organization" }),
    ).toHaveTextContent(/^Create organization$/);
  });
});

describe("G-4b search in the lists", () => {
  it("shows no search box with 8 or fewer workspaces and organizations", async () => {
    h.workspaces = many(8);
    h.organizations = manyOrgs(8);
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    await screen.findByRole("group", { name: "Workspaces" });
    expect(screen.queryByPlaceholderText("Search workspaces")).toBeNull();
    await userEvent.click(within(menu()).getByRole("button", { name: "Acme" }));
    await screen.findByRole("group", { name: "Organizations" });
    expect(screen.queryByPlaceholderText("Search organizations")).toBeNull();
  });

  it("filters workspaces as you type, keeps the menu open, and says No matches", async () => {
    h.workspaces = many(12);
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    const search = within(list).getByRole("textbox", {
      name: "Search workspaces",
    });
    expect(search).toHaveAttribute("placeholder", "Search workspaces");
    expect(search.parentElement).toHaveStyle({ height: "32px" });
    await userEvent.click(search);
    await userEvent.keyboard("WORKSPACE 1");
    expect(search).toHaveValue("WORKSPACE 1");
    expect(search).toHaveFocus();
    expect(menu()).toBeInTheDocument();
    expect(
      within(list)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(
      expect.arrayContaining([
        "Workspace 1",
        "Workspace 10",
        "Workspace 11",
        "Workspace 12",
      ]),
    );
    expect(
      within(list).queryByRole("button", { name: "Workspace 2" }),
    ).toBeNull();
    await userEvent.keyboard("{ArrowLeft}{Home}{End}");
    expect(search).toHaveFocus();
    expect(
      screen.getByRole("group", { name: "Workspaces" }),
    ).toBeInTheDocument();
    await userEvent.clear(search);
    await userEvent.keyboard("zzz");
    expect(within(list).getByText("No matches")).toBeInTheDocument();
    expect(
      within(list).queryByRole("button", { name: "Workspace 1" }),
    ).toBeNull();
  });

  it("filters organizations as you type", async () => {
    h.organizations = manyOrgs(10);
    mount();
    await open();
    await userEvent.click(within(menu()).getByRole("button", { name: "Acme" }));
    const list = await screen.findByRole("group", { name: "Organizations" });
    const search = within(list).getByRole("textbox", {
      name: "Search organizations",
    });
    expect(search).toHaveAttribute("placeholder", "Search organizations");
    await userEvent.type(search, "org 3");
    expect(
      within(list).getByRole("button", { name: "Org 3" }),
    ).toBeInTheDocument();
    expect(within(list).queryByRole("button", { name: "Org 4" })).toBeNull();
    await userEvent.clear(search);
    await userEvent.type(search, "nothing");
    expect(within(list).getByText("No matches")).toBeInTheDocument();
  });

  it("still loads the next page when the workspace list is scrolled to its end", async () => {
    h.workspaces = many(12);
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    const scroller = within(list).getByRole("button", {
      name: "Workspace 2",
    }).parentElement;
    fireEvent.scroll(scroller);
    await waitFor(() => expect(h.fetchNextPage).toHaveBeenCalled());
  });
});

describe("G-4b arrow keys in the open menu", () => {
  it("moves focus between the top-level rows with ArrowDown, ArrowUp, Home and End", async () => {
    mount();
    await open();
    const rows = Array.from(menu().querySelectorAll("button")).filter(
      (b) => !b.closest('[role="group"]') && !b.dataset.arrowSkip,
    );
    expect(rows.length).toBeGreaterThan(4);
    await userEvent.keyboard("{ArrowDown}");
    expect(rows[0]).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(rows[1]).toHaveFocus();
    await userEvent.keyboard("{ArrowUp}");
    expect(rows[0]).toHaveFocus();
    await userEvent.keyboard("{End}");
    expect(rows[rows.length - 1]).toHaveFocus();
    expect(rows[rows.length - 1]).toHaveAccessibleName("Log out");
    await userEvent.keyboard("{ArrowDown}");
    expect(rows[0]).toHaveFocus();
    await userEvent.keyboard("{End}{Home}");
    expect(rows[0]).toHaveFocus();
  });

  it("closes on Escape and returns focus to the trigger", async () => {
    mount();
    const trigger = await open();
    await userEvent.keyboard("{ArrowDown}{Escape}");
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Workspace and account" }),
      ).toBeNull(),
    );
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it("closes on a click outside", async () => {
    mount();
    await open();
    await userEvent.click(document.querySelector(".MuiBackdrop-root"));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Workspace and account" }),
      ).toBeNull(),
    );
  });
});

describe("G-4b menu width below 640px", () => {
  it("is 240px wide on a wide screen and full width minus the 16px gutters on a narrow one", async () => {
    mount();
    await open();
    expect(menu()).toHaveStyle({ width: "240px" });
    cleanup();
    window.matchMedia = (query) => ({
      matches: true,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    });
    mount();
    await open();
    expect(menu().style.width || getComputedStyle(menu()).width).toBe(
      "calc(100vw - 32px)",
    );
  });
});
