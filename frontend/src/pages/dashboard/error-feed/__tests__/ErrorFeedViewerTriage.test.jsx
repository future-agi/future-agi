import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ErrorFeedDetailView from "../ErrorFeedDetailView";
import ErrorFeedFilters from "../components/ErrorFeedFilters";
import ErrorFeedTable from "../components/ErrorFeedTable";
import ErrorMetadataPanel from "../components/ErrorMetadataPanel";
import { FEED_PAGE_STATE } from "../feedPageState";

const mocks = vi.hoisted(() => ({
  organization: {
    currentOrganizationId: "org-1",
    currentOrganizationRole: "Member",
    orgLevel: 3,
    isReady: true,
  },
  workspace: {
    currentWorkspaceId: "ws-1",
    currentWorkspaceRole: "workspace_viewer",
    wsLevel: 1,
    isReady: true,
  },
  auth: {
    user: {
      organization_role: "Member",
      default_workspace_role: "workspace_viewer",
    },
    role: "workspace_viewer",
    orgLevel: 3,
    wsLevel: 1,
  },
  useOrgMembersInfinite: vi.fn(() => ({
    data: [],
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  })),
  updateIssueMutate: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ id: "E-VIEWER1" }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mocks.organization,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mocks.workspace,
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembersInfinite: mocks.useOrgMembersInfinite,
}));

vi.mock("src/api/shared-links", () => ({
  useSharedIssueSidebar: () => ({ data: undefined, isLoading: false }),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedList: () => ({ data: { data: [] }, isLoading: false }),
  useErrorFeedRedirect: () => ({
    data: { resolved_cluster_id: "E-VIEWER1" },
    isLoading: false,
    isError: false,
  }),
  useErrorFeedDetail: () => ({
    data: {
      row: {
        cluster_id: "E-VIEWER1",
        project_id: "proj-1",
        error: { name: "Timeout in retrieval", type: "ToolError" },
        status: "escalating",
        severity: "high",
        assignees: ["owner@acme.test"],
        trace_count: 5,
        first_seen: "2026-10-21T12:00:00Z",
      },
    },
    isLoading: false,
  }),
  useErrorFeedSidebar: () => ({ data: undefined, isLoading: false }),
  useLinearTeams: () => ({ data: undefined, isLoading: false }),
  useCreateLinearIssue: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateErrorFeedIssue: () => ({
    mutate: mocks.updateIssueMutate,
    isPending: false,
  }),
  useExportErrorFeedTraces: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  issueEpochStatus: () => null,
  issueKey: (p, c) => `${p}:${c}`,
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
  useIssueEpoch: () => ({ status: null, known: true }),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: false, isLoading: false }),
}));

vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("../useAnalyzeRunner", () => ({ useAnalyzeRunner: () => {} }));
vi.mock("../components/OverviewTab", () => ({ default: () => null }));
vi.mock("../components/TracesTab", () => ({ default: () => null }));
vi.mock("../components/TrendsTab", () => ({ default: () => null }));
vi.mock("../components/ClusterHeadlineCard", () => ({ default: () => null }));
vi.mock("../components/AnalyzeTab", () => ({ default: () => null }));
vi.mock("../epoch/IssueEpochAction", () => ({ default: () => null }));
vi.mock("../epoch/IssueEpochStrip", () => ({ default: () => null }));
vi.mock("../epoch/RunEpochDrawer", () => ({ default: () => null }));

const renderWithQuery = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {ui}
    </QueryClientProvider>,
  );

const sampleIssue = {
  cluster_id: "E-VIEWER1",
  project_id: "proj-1",
  project: "Support Bot",
  error: { name: "Timeout in retrieval", type: "ToolError" },
  source: "scanner",
  status: "escalating",
  severity: "high",
  assignees: ["owner@acme.test"],
  trace_count: 5,
  users_affected: 2,
  fix_layer: "tools",
  trends: [],
  events_7d: 0,
  first_seen: "2026-10-21T12:00:00Z",
  last_seen: "2026-10-22T12:00:00Z",
};

describe("Error Feed viewer role gating", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.organization = {
      currentOrganizationId: "org-1",
      currentOrganizationRole: "Member",
      orgLevel: 3,
      isReady: true,
    };
    mocks.workspace = {
      currentWorkspaceId: "ws-1",
      currentWorkspaceRole: "workspace_viewer",
      wsLevel: 1,
      isReady: true,
    };
    mocks.auth = {
      user: {
        organization_role: "Member",
        default_workspace_role: "workspace_viewer",
      },
      role: "workspace_viewer",
      orgLevel: 3,
      wsLevel: 1,
    };
  });

  it("hides Status, Severity, and Owner controls from viewers in ErrorMetadataPanel", () => {
    renderWithQuery(<ErrorMetadataPanel error={sampleIssue} />);

    expect(
      screen.queryByRole("button", { name: "Change status" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Change assignee" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Escalating")).toBeInTheDocument();
    expect(screen.getByText("High")).toBeInTheDocument();
    expect(screen.getByText("owner@acme.test")).toBeInTheDocument();
    for (const [orgId] of mocks.useOrgMembersInfinite.mock.calls) {
      expect(orgId).toBeFalsy();
    }
  });

  it("shows triage dropdowns to workspace_member in ErrorMetadataPanel", () => {
    mocks.workspace.currentWorkspaceRole = "workspace_member";
    mocks.workspace.wsLevel = 3;

    renderWithQuery(<ErrorMetadataPanel error={sampleIssue} />);

    expect(
      screen.getByRole("button", { name: "Change status" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Change assignee" }),
    ).toBeInTheDocument();
  });

  it("offers a viewer to look at the alerts, not to set them up or connect Linear", () => {
    renderWithQuery(<ErrorMetadataPanel error={sampleIssue} />);

    expect(screen.getByRole("button", { name: "View" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Set up" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect" })).toBeNull();
  });

  it("offers a member to set up alerts and connect Linear", () => {
    mocks.workspace.currentWorkspaceRole = "workspace_member";
    mocks.workspace.wsLevel = 3;

    renderWithQuery(<ErrorMetadataPanel error={sampleIssue} />);

    expect(screen.getByRole("button", { name: "Set up" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect" })).toBeInTheDocument();
  });

  it("hides the Resolve button and More actions menu from viewers on ErrorFeedDetailView", () => {
    renderWithQuery(<ErrorFeedDetailView />);

    expect(
      screen.queryByRole("button", { name: "Resolve" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "More actions" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Export" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy cluster ID" }),
    ).toBeInTheDocument();
  });

  it("shows the Resolve button and More actions menu to editors on ErrorFeedDetailView", () => {
    mocks.workspace.currentWorkspaceRole = "workspace_member";
    mocks.workspace.wsLevel = 3;

    renderWithQuery(<ErrorFeedDetailView />);

    expect(screen.getByRole("button", { name: "Resolve" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "More actions" }),
    ).toBeInTheDocument();
  });

  it("ignores the E resolve shortcut for viewers", () => {
    renderWithQuery(<ErrorFeedDetailView />);

    fireEvent.keyDown(window, { key: "e" });

    expect(mocks.updateIssueMutate).not.toHaveBeenCalled();
  });

  it("keeps the E resolve shortcut for editors", () => {
    mocks.workspace.currentWorkspaceRole = "workspace_member";
    mocks.workspace.wsLevel = 3;

    renderWithQuery(<ErrorFeedDetailView />);

    fireEvent.keyDown(window, { key: "e" });

    expect(mocks.updateIssueMutate).toHaveBeenCalledWith({
      clusterId: "E-VIEWER1",
      status: "resolved",
    });
  });

  it("hides row selection checkboxes and bulk actions when canTriage is false", () => {
    renderWithQuery(
      <>
        <ErrorFeedFilters
          selected={["E-VIEWER1"]}
          onClearSelection={vi.fn()}
          canTriage={false}
        />
        <ErrorFeedTable
          rows={[sampleIssue]}
          totalCount={1}
          pageState={FEED_PAGE_STATE.FEED}
          selected={["E-VIEWER1"]}
          onSelect={vi.fn()}
          onSelectAll={vi.fn()}
          canTriage={false}
        />
      </>,
    );

    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(
      screen.queryByRole("button", { name: "Bulk actions" }),
    ).not.toBeInTheDocument();
  });

  it("shows row selection checkboxes and bulk actions when canTriage is true", () => {
    renderWithQuery(
      <>
        <ErrorFeedFilters
          selected={["E-VIEWER1"]}
          onClearSelection={vi.fn()}
          canTriage
        />
        <ErrorFeedTable
          rows={[sampleIssue]}
          totalCount={1}
          pageState={FEED_PAGE_STATE.FEED}
          selected={["E-VIEWER1"]}
          onSelect={vi.fn()}
          onSelectAll={vi.fn()}
          canTriage
        />
      </>,
    );

    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(
      screen.getByRole("button", { name: "Bulk actions" }),
    ).toBeInTheDocument();
  });
});
