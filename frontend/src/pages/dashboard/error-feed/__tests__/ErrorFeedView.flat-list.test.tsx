import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

// Error Feed renders a flat list of issues in server order without project
// group headers, while the toolbar project select still narrows the request.
const { axiosGet, fetchAllObserveProjects } = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  fetchAllObserveProjects: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGet },
  endpoints: {
    errorFeed: {
      list: "/tracer/feed/issues/",
      stats: "/tracer/feed/issues/stats/",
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
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "organization-1" }),
}));
vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
}));

import ErrorFeedView from "../ErrorFeedView";
import { useErrorFeedStore } from "../store";

const issue = (
  id: string,
  name: string,
  project: string,
  projectId: string,
  lastSeen: string,
) => ({
  cluster_id: id,
  error: { name, type: "ToolError" },
  source: "scanner",
  severity: "high",
  status: "escalating",
  trace_count: 3,
  users_affected: 1,
  fix_layer: "tools",
  trends: [],
  events_7d: 0,
  project,
  project_id: projectId,
  last_seen: lastSeen,
});

const page = (data: ReturnType<typeof issue>[]) => ({
  data: {
    status: true,
    result: { data, total: data.length, limit: 25, offset: 0 },
  },
});

const ROWS = [
  issue("c-1", "Timeout in search", "Alpha app", "p-a", "2026-11-30T10:00:00Z"),
  issue("c-2", "Bad tool args", "Beta app", "p-b", "2026-11-30T12:00:00Z"),
  issue("c-3", "Empty answer", "Alpha app", "p-a", "2026-11-29T09:00:00Z"),
];

const renderPage = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ErrorFeedView />
    </QueryClientProvider>,
  );

describe("ErrorFeedView flat issue list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useErrorFeedStore.setState({
      searchQuery: "",
      selectedProject: "",
      selectedStatus: "",
      selectedSeverity: "",
      selectedFixLayer: "",
      selectedSource: "",
      page: 0,
    });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-a", name: "Alpha app" },
      { id: "p-b", name: "Beta app" },
      { id: "p-c", name: "Gamma app" },
    ]);
  });

  it("renders rows from multiple projects as a flat list in server order without group headers", async () => {
    axiosGet.mockResolvedValue(page(ROWS));

    renderPage();

    await screen.findByText("Timeout in search");
    expect(
      screen.queryByTestId("project-group-header"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Collapse|Expand/i }),
    ).not.toBeInTheDocument();

    const bodyRows = screen
      .getAllByRole("row")
      .slice(1)
      .map((row) => row.textContent ?? "");
    expect(bodyRows).toHaveLength(3);
    expect(bodyRows[0]).toContain("Timeout in search");
    expect(bodyRows[1]).toContain("Bad tool args");
    expect(bodyRows[2]).toContain("Empty answer");
  });

  it("narrows the request when a project is chosen from All Projects", async () => {
    axiosGet.mockResolvedValue(page(ROWS));
    renderPage();
    await screen.findByText("Timeout in search");
    axiosGet.mockResolvedValue(page([ROWS[0], ROWS[2]]));

    fireEvent.click(screen.getByRole("combobox", { name: "All Projects" }));
    const listbox = await screen.findByRole("listbox");
    fireEvent.click(
      within(listbox).getByRole("option", { name: "Alpha app" }),
    );

    await vi.waitFor(() =>
      expect(axiosGet).toHaveBeenCalledWith(
        "/tracer/feed/issues/",
        expect.objectContaining({
          params: expect.objectContaining({ project_id: "p-a" }),
        }),
      ),
    );
    expect(axiosGet).toHaveBeenCalledWith(
      "/tracer/feed/issues/stats/",
      expect.objectContaining({
        params: expect.objectContaining({ project_id: "p-a" }),
      }),
    );
    await vi.waitFor(() => {
      expect(screen.getByText("Empty answer")).toBeInTheDocument();
      expect(screen.queryByText("Bad tool args")).not.toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("project-group-header"),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("sends every selected project and keeps the flat list", async () => {
    axiosGet.mockResolvedValue(page(ROWS));
    renderPage();
    await screen.findByText("Timeout in search");

    fireEvent.click(screen.getByRole("combobox", { name: "All Projects" }));
    const listbox = await screen.findByRole("listbox");
    fireEvent.click(
      within(listbox).getByRole("option", { name: "Alpha app" }),
    );
    fireEvent.click(screen.getByRole("combobox", { name: "Alpha app" }));
    const listbox2 = await screen.findByRole("listbox");
    fireEvent.click(
      within(listbox2).getByRole("option", { name: "Beta app" }),
    );

    await vi.waitFor(() =>
      expect(axiosGet).toHaveBeenCalledWith(
        "/tracer/feed/issues/",
        expect.objectContaining({
          params: expect.objectContaining({ project_id: "p-a,p-b" }),
        }),
      ),
    );
    expect(axiosGet).toHaveBeenCalledWith(
      "/tracer/feed/issues/stats/",
      expect.objectContaining({
        params: expect.objectContaining({ project_id: "p-a,p-b" }),
      }),
    );
    expect(
      screen.queryByTestId("project-group-header"),
    ).not.toBeInTheDocument();
  });
});
