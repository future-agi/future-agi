import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ObserveListView from "./ObserveListView";
import ConfigureProject from "../project-detail/ConfigureProject";
import ProjectWrapperView from "./ProjectWrapperView";

const state = vi.hoisted(() => ({
  organizationRole: null,
  workspaceRole: "workspace_viewer",
  ready: true,
  mutate: vi.fn(),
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
  useQueryClient: () => ({ getQueriesData: () => [] }),
  useMutation: () => ({ mutate: state.mutate }),
}));
vi.mock("src/api/project/project-detail", () => {
  const data = { id: "project", name: "Example", sampling_rate: 0.5 };
  return { useGetProjectDetails: () => ({ data }) };
});
vi.mock("./RightSection/ProjectRightSection", () => ({ default: () => null }));
vi.mock("./ExperimentListView", () => ({ default: () => null }));
vi.mock("./ProjectFtux", () => ({ default: () => null }));
// The OTLP forwarding section reads the signed-in user's role from the auth
// context, which these tests do not render.
vi.mock("../project-detail/OtlpForwardingSettings", () => ({
  default: () => null,
}));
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
  state.mutate.mockClear();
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

  it("keeps Update off for a viewer once the settings are valid", async () => {
    openSettings();
    // The form checks its values after the first render; until then Update is
    // off for anyone. Wait past that, so only the role can keep it off.
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));

    const update = screen.getByRole("button", { name: "update-project" });
    expect(update).toBeDisabled();
    fireEvent.click(update);
    // The form validates before it submits; let that finish before checking.
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(state.mutate).not.toHaveBeenCalled();
  });

  it("lets a member save the same settings", async () => {
    state.workspaceRole = "workspace_member";
    openSettings();

    const update = screen.getByRole("button", { name: "update-project" });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);

    await waitFor(() =>
      expect(state.mutate).toHaveBeenCalledWith(
        expect.objectContaining({ project_id: "project", name: "Example" }),
      ),
    );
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
