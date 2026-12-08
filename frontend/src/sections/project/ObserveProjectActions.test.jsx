import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import ObserveListView from "./ObserveListView";
import ConfigureProject from "../project-detail/ConfigureProject";
import ProjectWrapperView from "./ProjectWrapperView";

const state = vi.hoisted(() => ({
  organizationRole: null,
  workspaceRole: "workspace_viewer",
  ready: true,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationId: "org",
    currentOrganizationRole: state.organizationRole,
    isReady: state.ready,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws",
    currentWorkspaceRole: state.workspaceRole,
    isReady: state.ready,
  }),
}));
vi.mock("@tanstack/react-query", async (original) => ({
  ...(await original()),
  useQuery: () => ({ data: { totalRows: 1 } }),
  useQueryClient: () => ({}),
  useMutation: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/project/project-detail", () => {
  const data = { id: "project", name: "Example", sampling_rate: 0.5 };
  return { useGetProjectDetails: () => ({ data }) };
});
vi.mock("./RightSection/ProjectRightSection", () => ({ default: () => null }));
vi.mock("./ExperimentListView", () => ({ default: () => null }));
vi.mock("./ProjectFtux", () => ({ default: () => null }));
vi.mock("../projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("./ObserveListView", async () => {
  const { forwardRef } = await import("react");
  return { default: forwardRef(vi.fn((_props, _ref) => null)) };
});
vi.mock("src/components/hook-form", async (original) => ({
  ...(await original()),
  RHFSlider: () => null,
}));

const DELETE_REASON =
  "Only workspace or organization admins can delete projects.";

beforeEach(() => {
  state.organizationRole = null;
  state.workspaceRole = "workspace_viewer";
  state.ready = true;
});

// The project grid is stubbed, so select a row the way the grid reports one.
const selectOneProject = () => {
  window.history.pushState({}, "", "/dashboard/observe");
  render(
    <HelmetProvider>
      <ProjectWrapperView />
    </HelmetProvider>,
  );
  act(() =>
    ObserveListView.render.mock.lastCall[0].onSelectionChanged({
      data: { id: "project" },
    }),
  );
};

const openSettings = () =>
  render(
    <ConfigureProject
      open
      module="observe"
      id="project"
      onClose={vi.fn()}
      refreshGrid={vi.fn()}
    />,
  );

describe("Observe project list: deleting selected projects", () => {
  it.each(["workspace_viewer", "workspace_member"])(
    "disables Delete and says why for %s",
    (role) => {
      state.workspaceRole = role;
      selectOneProject();
      expect(screen.getByText("1 selected")).toBeVisible();
      expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
      expect(
        screen.getByLabelText(`Delete: ${DELETE_REASON}`),
      ).toBeInTheDocument();
    },
  );

  it("lets a workspace admin open the delete confirmation", () => {
    state.workspaceRole = "workspace_admin";
    selectOneProject();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(screen.getByText("Delete Project")).toBeInTheDocument();
  });
});

describe("Observe project settings", () => {
  it("shows a viewer the settings without letting them change anything", () => {
    openSettings();
    const name = screen.getByRole("textbox", { name: "Project Name" });
    expect(name).toHaveValue("Example");
    expect(name).toBeDisabled();
    expect(
      screen.getByRole("textbox", {
        name: "Contact attribute for eval sampling",
      }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "update-project" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "delete-project" })).toBeDisabled();
    expect(
      screen.getByText("Ask a workspace admin for edit access."),
    ).toBeInTheDocument();
  });

  it("lets a member rename the project but not delete it", () => {
    state.workspaceRole = "workspace_member";
    openSettings();
    expect(screen.getByRole("textbox", { name: "Project Name" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "delete-project" })).toBeDisabled();
    expect(screen.getByText(DELETE_REASON)).toBeInTheDocument();
  });

  it("lets a workspace admin rename and delete the project", () => {
    state.workspaceRole = "workspace_admin";
    openSettings();
    expect(screen.getByRole("textbox", { name: "Project Name" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "delete-project" })).toBeEnabled();
    expect(screen.queryByText(DELETE_REASON)).toBeNull();
  });

  it("uses the organization role of an organization admin", () => {
    state.organizationRole = "Admin";
    openSettings();
    expect(screen.getByRole("textbox", { name: "Project Name" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "delete-project" })).toBeEnabled();
  });

  it("allows nothing until the workspace is known", () => {
    state.workspaceRole = "workspace_admin";
    state.ready = false;
    openSettings();
    expect(screen.getByRole("textbox", { name: "Project Name" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "delete-project" })).toBeDisabled();
  });
});
