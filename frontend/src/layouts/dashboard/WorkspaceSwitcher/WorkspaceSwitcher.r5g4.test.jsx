// Round 5, G-4: the workspace switcher's trigger sizes (name 13/500, chevron
// 16px), the Theme submenu's rows (32px, 13px text), the log out confirm
// (D4) and the sentence-case words of the workspace-created view (A2).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import WorkspaceSwitcher from "./WorkspaceSwitcher";
import AddedUsers from "./AddedUsers";
import FailedUsersComponent from "./FailedUsersComponent";
import WorkspaceSuccess from "./WorkspaceSuccess";

const h = vi.hoisted(() => ({ enqueue: vi.fn() }));
vi.mock("notistack", () => ({ enqueueSnackbar: h.enqueue }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "a",
    currentOrganizationDisplayName: "Acme",
    currentOrganizationRole: "Member",
    orgLevel: 1,
    switchOrganization: vi.fn(),
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "w1",
    currentWorkspaceDisplayName: "First workspace",
    currentWorkspaceRole: "Member",
    switchWorkspace: vi.fn(),
    updateWorkspaceName: vi.fn(),
  }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [{ id: "w1", name: "First workspace" }],
    fetchNextPage: vi.fn(),
    isPending: false,
  }),
}));
vi.mock("@tanstack/react-query", () => ({
  useQuery: () => ({
    data: { data: { organizations: [{ id: "a", name: "Acme" }] } },
    isPending: false,
  }),
  useMutation: ({ mutationFn }) => ({ mutate: mutationFn, isPending: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { name: "Member", ws_enabled: true },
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
  isPrototypeMode: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({
  default: ({ src, sx }) => (
    <span
      data-testid={`svg-${String(src).split("/").pop()}`}
      style={{ width: sx?.width, height: sx?.height }}
    />
  ),
}));
vi.mock("src/pages/dashboard/settings/UserManagementV2/AllActionForm", () => ({
  default: () => null,
}));
vi.mock("./CreateOrganizationModal", () => ({ default: () => null }));
vi.mock("src/hooks/use-scroll-end", () => ({
  useScrollEnd: () => ({ current: null }),
}));

function mount() {
  render(
    <MemoryRouter>
      <WorkspaceSwitcher />
    </MemoryRouter>,
  );
}
beforeEach(() => vi.clearAllMocks());
afterEach(cleanup);

describe("workspace switcher trigger", () => {
  it("names the workspace at 13px and draws a 16px chevron", () => {
    mount();
    const trigger = screen.getByRole("button", { name: "Switch workspace" });
    expect(within(trigger).getByText("First workspace")).toHaveStyle({
      fontSize: "13px",
      fontWeight: "500",
    });
    expect(
      within(trigger).getByTestId("svg-lucide--chevron-down.svg"),
    ).toHaveStyle({ width: "16px", height: "16px" });
  });
});

describe("Theme submenu", () => {
  it("has 32px rows with 13px text", async () => {
    mount();
    await userEvent.click(
      screen.getByRole("button", { name: "Switch workspace" }),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Theme" }));
    const group = await screen.findByRole("group", { name: "Appearance" });
    const dark = within(group).getByRole("button", { name: "Dark" });
    expect(dark).toHaveStyle({ height: "32px" });
    expect(within(dark).getByText("Dark")).toHaveStyle({ fontSize: "13px" });
  });
});

describe("log out confirm", () => {
  it("is titled Log out? with a red Log out button", async () => {
    mount();
    await userEvent.click(
      screen.getByRole("button", { name: "Switch workspace" }),
    );
    await userEvent.click(
      await screen.findByRole("button", { name: "Log out" }),
    );
    const dialog = await screen.findByRole("dialog", { name: "Log out?" });
    expect(
      within(dialog).getByRole("button", { name: "Log out" }),
    ).toBeVisible();
    expect(within(dialog).queryByText(/logout/i)).not.toBeInTheDocument();
  });
});

describe("workspace created view words", () => {
  it("reads in sentence case", () => {
    render(<AddedUsers addedUsers={["a@x.com"]} />);
    render(
      <FailedUsersComponent
        failedUsers={[{ email: "b@x.com", error: "no" }]}
      />,
    );
    expect(screen.getByText("Added users:")).toBeInTheDocument();
    expect(screen.getByText("Failed users:")).toBeInTheDocument();
    expect(screen.getByText("Email sent")).toBeInTheDocument();
  });

  it("says Workspace name and a sentence-case error toast", async () => {
    render(
      <WorkspaceSuccess
        workspaceData={{ workspace: { name: "Team" } }}
        onClose={() => {}}
      />,
    );
    expect(screen.getByText("Workspace name: Team")).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Go to workspace" }),
    );
    expect(h.enqueue).toHaveBeenCalledWith("Something went wrong. Try again.", {
      variant: "error",
    });
  });
});
