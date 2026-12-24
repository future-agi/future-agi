import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen } from "src/utils/test-utils";
import UserDetailTabBar from "../CrossProjectUserDetailPage/UserDetailTabBar";
import UsersPageTabBar from "../UsersPageTabBar";

const saved = vi.hoisted(() => ({ views: [] }));
vi.mock("src/api/project/saved-views", () => ({
  SAVED_VIEWS_KEY: "saved-views",
  useGetWorkspaceSavedViews: () => ({ data: { custom_views: saved.views } }),
  useCreateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useDeleteWorkspaceSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({
    getViewConfig: () => ({}),
    setActiveViewConfig: vi.fn(),
  }),
}));
vi.mock("src/components/observe-tabs/FixedTab", () => ({
  default: () => null,
}));

const plusFor = (bar, role) => {
  const { container } = render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      {bar}
    </AuthContext.Provider>,
  );
  return container.querySelector("[data-create-view-btn]");
};
const popover = () => document.querySelector(".MuiPopover-root");

const BARS = [
  [
    "Users",
    <UsersPageTabBar
      key="users"
      activeTab="all"
      onTabChange={vi.fn()}
      getConfig={() => ({})}
      applyConfig={vi.fn()}
    />,
  ],
  [
    "one user's page",
    <UserDetailTabBar key="user" activeTab="sessions" onTabChange={vi.fn()} />,
  ],
];

// A person's own view, the only kind a workspace's list holds. The server
// refuses a Viewer its rename and delete too (futureagi/tracer/tests/
// test_viewer_saved_view_writes.py).
describe.each(BARS)("a saved view's tab on %s", (_page, bar) => {
  beforeEach(() => {
    saved.views = [
      {
        id: "858095ba-174e-5b62-a885-8e1b81732aaa",
        name: "Heavy users",
        tab_type: "users",
        visibility: "personal",
        position: 1,
        icon: null,
        config: {},
        created_by: { id: "u", name: "Asha Rao", email: "asha@example.com" },
        created_at: "2026-12-01T10:00:00Z",
        updated_at: "2026-12-01T10:00:00Z",
      },
    ];
  });
  afterEach(() => {
    saved.views = [];
  });
  const close = () =>
    screen.queryByRole("button", { name: "Close view Heavy users" });
  const renameField = () => {
    fireEvent.contextMenu(screen.getByText("Heavy users"));
    return screen.queryByDisplayValue("Heavy users");
  };

  it.each(["Viewer", "workspace_viewer"])(
    "is neither closed nor renamed by a %s",
    (role) => {
      plusFor(bar, role);
      expect(close()).toBeNull();
      expect(renameField()).toBeNull();
      expect(screen.getByText("Heavy users")).toBeInTheDocument();
    },
  );

  it.each(["Member", "workspace_member", undefined])(
    "is closed and renamed by somebody who may write (role %s)",
    (role) => {
      plusFor(bar, role);
      expect(close()).toBeInTheDocument();
      expect(renameField()).toBeInTheDocument();
    },
  );
});

describe.each(BARS)("Save current view on %s", (_page, bar) => {
  it.each(["Viewer", "workspace_viewer"])(
    "is off for a %s, with the reason",
    (role) => {
      const plus = plusFor(bar, role);
      expect(plus).toHaveAttribute("aria-disabled", "true");
      expect(plus).toHaveAccessibleName(
        "Viewers can't save or share views. Ask a workspace admin for Member access.",
      );
      fireEvent.click(plus);
      expect(popover()).toBeNull();
    },
  );

  it.each(["Member", "workspace_member", undefined])(
    "opens for somebody who may write (role %s)",
    (role) => {
      const plus = plusFor(bar, role);
      expect(plus).not.toHaveAttribute("aria-disabled");
      expect(plus).toHaveAccessibleName("Save current view");
      fireEvent.click(plus);
      expect(popover()).toBeInTheDocument();
    },
  );
});
