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

const narrowMedia = (query) => ({
  matches: /max-width:\s*639/.test(query),
  media: query,
  addEventListener: () => {},
  removeEventListener: () => {},
  addListener: () => {},
  removeListener: () => {},
});

describe("G-24c workspace list inside the screen below 640px", () => {
  it("opens the workspace list full width minus gutters, under its row, not beside the menu", async () => {
    h.workspaces = many(12);
    window.matchMedia = narrowMedia;
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    expect(list.style.width).toBe("calc(100vw - 32px)");
    const popper = list.parentElement;
    await waitFor(() =>
      expect(popper).toHaveAttribute(
        "data-popper-placement",
        expect.stringMatching(/^(bottom|top)/),
      ),
    );
  });

  it("keeps the 240px side list on a wide screen", async () => {
    h.workspaces = many(12);
    mount();
    await open();
    await userEvent.click(
      within(menu()).getByRole("button", { name: "Workspace 1" }),
    );
    const list = await screen.findByRole("group", { name: "Workspaces" });
    expect(list.style.width).toBe("");
    await waitFor(() =>
      expect(list.parentElement).toHaveAttribute(
        "data-popper-placement",
        expect.stringMatching(/^right/),
      ),
    );
  });
});
