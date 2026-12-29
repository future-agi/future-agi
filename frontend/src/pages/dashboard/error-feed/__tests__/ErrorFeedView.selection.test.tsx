import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";

// Bulk actions on the Error Feed act only on rows the user can see: a new
// list query clears the selection and a refetch drops rows that left.
const { axiosGet, axiosPatch, fetchAllObserveProjects, workspace } =
  vi.hoisted(() => ({
    axiosGet: vi.fn(),
    axiosPatch: vi.fn(),
    fetchAllObserveProjects: vi.fn(),
    workspace: { id: "workspace-1" },
  }));

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGet, patch: axiosPatch },
  endpoints: {
    errorFeed: {
      list: "/tracer/feed/issues/",
      stats: "/tracer/feed/issues/stats/",
      update: (id: string) => `/tracer/feed/issues/${id}/`,
    },
  },
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: workspace.id }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "organization-1" }),
}));
vi.mock("src/utils/errorFeedPermissions", () => ({
  useCanTriageErrorFeed: () => true,
}));
vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
}));

import ErrorFeedView from "../ErrorFeedView";
import { useErrorFeedStore } from "../store";

const issue = (id: string, name: string) => ({
  cluster_id: id,
  error: { name, type: "ToolError" },
  source: "scanner",
  severity: "high",
  status: "for_review",
  trace_count: 3,
  users_affected: 1,
  fix_layer: "tools",
  trends: [],
  project: "Alpha app",
  project_id: "p-a",
  last_seen: "2026-11-30T10:00:00Z",
});

const page = (data: ReturnType<typeof issue>[]) => ({
  data: {
    status: true,
    result: { data, total: data.length, limit: 25, offset: 0 },
  },
});

const TIMEOUT = [
  issue("t-1", "timeout one"),
  issue("t-2", "timeout two"),
  issue("t-3", "timeout three"),
];
const PARSE = [
  issue("p-1", "parse one"),
  issue("p-2", "parse two"),
  issue("p-3", "parse three"),
];

// Answer the list request by its search param, like the API does.
const serveBySearch = () =>
  axiosGet.mockImplementation((_url: string, config?: { params?: any }) =>
    Promise.resolve(page(config?.params?.search === "parse" ? PARSE : TIMEOUT)),
  );

const renderPage = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <ErrorFeedView />
    </QueryClientProvider>,
  );
  return queryClient;
};

const tick = (name: string) => {
  const row = screen.getByText(name).closest("tr") as HTMLElement;
  fireEvent.click(within(row).getByRole("checkbox"));
};

const markResolved = async () => {
  fireEvent.click(screen.getByRole("button", { name: /Bulk actions/i }));
  fireEvent.click(await screen.findByText("Mark as Resolved"));
};

const patchedIds = () =>
  axiosPatch.mock.calls.map(([url]) => String(url).split("/").at(-2));

describe("ErrorFeedView row selection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    workspace.id = "workspace-1";
    axiosPatch.mockResolvedValue({ data: { status: true } });
    useErrorFeedStore.setState({
      searchQuery: "",
      selectedProject: "",
      selectedStatus: "",
      selectedSeverity: "",
      selectedFixLayer: "",
      selectedSource: "",
      selectedErrorType: "",
      timeRange: "30",
      page: 0,
    });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-a", name: "Alpha app" },
    ]);
    serveBySearch();
  });

  it.each([
    ["search", () => useErrorFeedStore.getState().setSearchQuery("parse")],
    ["project", () => useErrorFeedStore.getState().setSelectedProject("p-a")],
    ["time range", () => useErrorFeedStore.getState().setTimeRange("7")],
    ["severity", () => useErrorFeedStore.getState().setSelectedSeverity("low")],
    ["page", () => useErrorFeedStore.getState().setPage(1)],
  ])("clears the selection when the %s changes", async (_label, change) => {
    renderPage();
    await screen.findByText("timeout one");
    tick("timeout one");
    tick("timeout two");
    expect(screen.getByText("2 issues selected")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Bulk actions/i }),
    ).toBeInTheDocument();

    act(() => change());

    await vi.waitFor(() =>
      expect(screen.queryByText(/issues? selected/)).not.toBeInTheDocument(),
    );
    expect(
      screen.queryByRole("button", { name: /Bulk actions/i }),
    ).not.toBeInTheDocument();
  });

  it("clears the selection when the workspace changes", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const view = () => (
      <QueryClientProvider client={queryClient}>
        <ErrorFeedView />
      </QueryClientProvider>
    );
    const { rerender } = render(view());
    await screen.findByText("timeout one");
    tick("timeout one");
    tick("timeout two");
    expect(screen.getByText("2 issues selected")).toBeInTheDocument();

    // A rerender in the same workspace keeps the selection.
    rerender(view());
    expect(screen.getByText("2 issues selected")).toBeInTheDocument();

    workspace.id = "workspace-2";
    rerender(view());

    await vi.waitFor(() =>
      expect(screen.queryByText(/issues? selected/)).not.toBeInTheDocument(),
    );
    expect(
      screen.queryByRole("button", { name: /Bulk actions/i }),
    ).not.toBeInTheDocument();
  });

  it("PATCHes only the visible ticked rows after the search changes", async () => {
    renderPage();
    await screen.findByText("timeout one");
    TIMEOUT.forEach((r) => tick(r.error.name));
    expect(screen.getByText("3 issues selected")).toBeInTheDocument();

    act(() => useErrorFeedStore.getState().setSearchQuery("parse"));
    await screen.findByText("parse one");
    expect(screen.queryByText(/issues? selected/)).not.toBeInTheDocument();

    tick("parse two");
    expect(screen.getByText("1 issue selected")).toBeInTheDocument();
    await markResolved();

    await vi.waitFor(() => expect(axiosPatch).toHaveBeenCalledTimes(1));
    expect(patchedIds()).toEqual(["p-2"]);
    expect(axiosPatch).toHaveBeenCalledWith("/tracer/feed/issues/p-2/", {
      status: "resolved",
    });
  });

  it("drops a ticked row that leaves the list on a refetch with the same query", async () => {
    const queryClient = renderPage();
    await screen.findByText("timeout one");
    TIMEOUT.forEach((r) => tick(r.error.name));
    expect(screen.getByText("3 issues selected")).toBeInTheDocument();

    axiosGet.mockImplementation(() =>
      Promise.resolve(page([TIMEOUT[0], TIMEOUT[2]])),
    );
    await act(() =>
      queryClient.invalidateQueries({ queryKey: ["errorFeed", "list"] }),
    );
    await vi.waitFor(() =>
      expect(screen.queryByText("timeout two")).not.toBeInTheDocument(),
    );
    expect(await screen.findByText("2 issues selected")).toBeInTheDocument();

    await markResolved();

    await vi.waitFor(() => expect(axiosPatch).toHaveBeenCalledTimes(2));
    expect(patchedIds().sort()).toEqual(["t-1", "t-3"]);
  });
});
