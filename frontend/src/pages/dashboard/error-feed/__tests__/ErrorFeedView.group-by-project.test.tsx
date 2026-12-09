import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

// Error Feed groups the page's issues under one header per project, and the
// toolbar's project select narrows the list. Only the transport is replaced.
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

describe("ErrorFeedView grouping by project", () => {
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
    ]);
  });

  it("renders rows from two projects under two headers, newest project first", async () => {
    axiosGet.mockResolvedValue(page(ROWS));

    renderPage();

    await screen.findByText("Timeout in search");
    const headers = screen.getAllByTestId("project-group-header");
    expect(headers).toHaveLength(2);
    expect(headers[0]).toHaveTextContent("Beta app · 1 issue");
    expect(headers[1]).toHaveTextContent("Alpha app · 2 issues");

    const order = screen
      .getAllByRole("row")
      .map((row) => row.textContent ?? "")
      .filter((text) => /Beta app|Alpha app|Timeout|Bad tool|Empty/.test(text));
    expect(order[0]).toContain("Beta app");
    expect(order[1]).toContain("Bad tool args");
    expect(order[2]).toContain("Alpha app");
    expect(order[3]).toContain("Timeout in search");
    expect(order[4]).toContain("Empty answer");
  });

  it("folds one project to its header and unfolds it again", async () => {
    axiosGet.mockResolvedValue(page(ROWS));
    renderPage();
    await screen.findByText("Timeout in search");

    const toggle = screen.getByRole("button", { name: "Collapse Alpha app" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(toggle);

    expect(screen.queryByText("Timeout in search")).not.toBeInTheDocument();
    expect(screen.queryByText("Empty answer")).not.toBeInTheDocument();
    // Beta app stays open, and the folded header stays.
    expect(screen.getByText("Bad tool args")).toBeInTheDocument();
    expect(await screen.findAllByTestId("project-group-header")).toHaveLength(2);
    const folded = screen.getByRole("button", { name: "Expand Alpha app" });
    expect(folded).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(folded);

    expect(screen.getByText("Timeout in search")).toBeInTheDocument();
    expect(screen.getByText("Empty answer")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Collapse Alpha app" }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("folds from a click anywhere on the header row", async () => {
    axiosGet.mockResolvedValue(page(ROWS));
    renderPage();
    await screen.findByText("Timeout in search");

    fireEvent.click(screen.getAllByTestId("project-group-header")[1]);

    expect(screen.queryByText("Timeout in search")).not.toBeInTheDocument();
    expect(screen.getByText("Bad tool args")).toBeInTheDocument();
  });

  it("opens the project from its name without folding it", async () => {
    axiosGet.mockResolvedValue(page(ROWS));
    renderPage();
    await screen.findByText("Timeout in search");

    const name = screen.getByRole("link", { name: "Alpha app" });
    expect(name).toHaveAttribute("href", "/dashboard/observe/p-a/llm-tracing");
    fireEvent.click(name);

    expect(screen.getByText("Timeout in search")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Collapse Alpha app" }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("narrows the request to one project and drops the headers", async () => {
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
    await screen.findByText("Empty answer");
    expect(screen.queryByText("Bad tool args")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("project-group-header"),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("keeps project headers when multiple projects are selected", async () => {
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
    expect(await screen.findAllByTestId("project-group-header")).toHaveLength(2);
  });
});
