import { HelmetProvider } from "react-helmet-async";
import { describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import ObserveListView from "./ObserveListView";
import ConfigureProject from "../project-detail/ConfigureProject";
import ProjectWrapperView from "./ProjectWrapperView";

const state = vi.hoisted(() => ({ role: "workspace_viewer" }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org", isReady: true }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws", currentWorkspaceRole: state.role, isReady: true }),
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
vi.mock("../projects/LLMTracing/TraceFilterPanel", () => ({ default: () => null }));
vi.mock("./ObserveListView", async () => {
  const { forwardRef } = await import("react");
  return { default: forwardRef(vi.fn((_props, _ref) => null)) };
});
vi.mock("src/components/hook-form", async (original) => ({
  ...(await original()),
  RHFSlider: () => null,
}));

describe("Observe project write controls", () => {
  it("omits bulk delete for a viewer with a selected project", () => {
    state.role = "workspace_viewer";
    window.history.pushState({}, "", "/dashboard/observe");
    render(<HelmetProvider><ProjectWrapperView /></HelmetProvider>);
    act(() => ObserveListView.render.mock.lastCall[0].onSelectionChanged({ data: { id: "project" } }));
    expect(screen.getByText("1 selected")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });

  it.each([
    ["workspace_viewer", true, true],
    ["workspace_member", false, true],
    ["workspace_admin", false, false],
  ])("gates rename and delete independently for %s", (role, denyEdit, denyDelete) => {
    state.role = role;
    render(<ConfigureProject open module="observe" id="project" onClose={vi.fn()} refreshGrid={vi.fn()} />);
    expect(screen.getByRole("textbox", { name: "Project Name" }).disabled).toBe(denyEdit);
    expect(screen.getByRole("button", { name: "delete-project" }).disabled).toBe(denyDelete);
    if (denyEdit) expect(screen.getByRole("button", { name: "update-project" })).toBeDisabled();
  });
});
