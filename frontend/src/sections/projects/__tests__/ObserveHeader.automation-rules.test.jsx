// The project header opens the automation rules for people who may write to
// the workspace, and shows a Viewer nothing (the server answers them 403).
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  organizationRole: "Member",
  workspaceRole: "workspace_member",
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: h.get },
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ observeId: "project-1" }),
  useNavigate: () => vi.fn(),
  useLocation: () => ({
    pathname: "/dashboard/observe/project-1/llm-tracing",
    search: "",
  }),
}));
vi.mock("src/contexts/OrganizationContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrganization: () => ({
    isReady: true,
    currentOrganizationId: "organization-1",
    currentOrganizationRole: h.organizationRole,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspace: () => ({
    isReady: true,
    currentWorkspaceId: "workspace-1",
    currentWorkspaceRole: h.workspaceRole,
  }),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: (_key, initial) => [initial, vi.fn()],
}));
vi.mock("src/api/project/project-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetProjectDetails: () => ({
    data: { id: "project-1", name: "Support", source: "traces" },
    isPlaceholderData: false,
  }),
}));
vi.mock("../LLMTracing/common", () => ({
  PROJECT_SWITCHER_LIMIT: 50,
  useProjectList: () => ({ data: [], isLoading: false }),
  useProjectSwitcherPage: () => ({
    data: { projects: [], has_more: false },
    isLoading: false,
    isFetching: false,
    isPlaceholderData: false,
  }),
  DOC_LINKS: { llmTracing: "", sessions: "", users: "" },
}));
vi.mock("../LLMTracing/states", () => ({
  resetTraceGridStore: vi.fn(),
  resetSpanGridStore: vi.fn(),
  useLLMTracingStore: {
    getState: () => ({
      resetStates: vi.fn(),
      initUrlState_traceDetailDrawerOpen: vi.fn(),
      initUrlState_spanDetailDrawerOpen: vi.fn(),
    }),
  },
}));
vi.mock("../ProjectAgentLink", () => ({ default: () => null }));
vi.mock("src/sections/topics/why/ProjectChangesLink", () => ({
  default: () => null,
}));
vi.mock("src/sections/project/TagEditor", () => ({ default: () => null }));
vi.mock("../../project-detail/ConfigureProject", () => ({
  default: () => null,
}));
vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The rule form's filter panel is not part of this page.
vi.mock("src/sections/annotations/queues/view/create-rule-dialog", () => ({
  RuleFilterSection: () => null,
}));

import ObserveHeader from "../ObserveHeader";

const rulesButton = () =>
  screen.queryByRole("button", { name: "Automation rules" });

describe("Automation rules in the project header", () => {
  beforeEach(() => {
    h.get.mockReset();
    h.get.mockResolvedValue({
      data: { count: 0, next: null, previous: null, results: [] },
    });
  });

  it.each([
    ["a Member of the workspace", "Member", "workspace_member"],
    // An organization Admin writes to every workspace.
    ["an organization Admin", "Admin", "workspace_viewer"],
  ])(
    "opens this project's rules for %s",
    async (_who, organizationRole, workspaceRole) => {
      Object.assign(h, { organizationRole, workspaceRole });
      render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);
      const button = await screen.findByRole(
        "button",
        { name: "Automation rules" },
        { timeout: 20_000 },
      );
      // Nothing is asked before the person opens the window.
      expect(h.get).not.toHaveBeenCalledWith(
        expect.stringContaining("automation-rules"),
        expect.anything(),
      );
      fireEvent.click(button);
      expect(
        await screen.findByText("No automation rules"),
      ).toBeInTheDocument();
      expect(h.get).toHaveBeenCalledWith(
        "/model-hub/projects/project-1/automation-rules/",
        { params: { page: 1, limit: 25 } },
      );
    },
    30_000,
  );

  it("shows a Viewer no button", async () => {
    Object.assign(h, {
      organizationRole: "Viewer",
      workspaceRole: "workspace_viewer",
    });
    render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);
    await act(async () => {
      await import("../project-automation-rules");
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(rulesButton()).toBeNull();
  }, 30_000);
});
