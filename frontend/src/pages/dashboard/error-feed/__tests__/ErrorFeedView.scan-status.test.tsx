import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { deriveScanEmptyState, SCAN_EMPTY_KIND } from "../scanStatus";

const { axiosGet, fetchAllObserveProjects } = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  fetchAllObserveProjects: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGet, post: vi.fn() },
  endpoints: {
    errorFeed: {
      list: "/tracer/feed/issues/",
      stats: "/tracer/feed/issues/stats/",
    },
    project: {
      projectExperimentDetail: (id: string) => `/tracer/project/${id}/`,
      updateProject: "/tracer/project/update_project_name/",
    },
  },
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "organization-1" }),
}));
vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
}));

import ErrorFeedView from "../ErrorFeedView";
import { useErrorFeedStore } from "../store";

const emptyFeed = {
  data: { status: true, result: { data: [], total: 0, limit: 25, offset: 0 } },
};

const renderPage = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ErrorFeedView />
    </QueryClientProvider>,
  );
};

describe("ErrorFeedView scanning status empty states (TH-13980)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useErrorFeedStore.setState({
      searchQuery: "",
      selectedProject: "",
      selectedEnvironment: "",
      selectedStatus: "",
      selectedSeverity: "",
      selectedErrorType: "",
      selectedFixLayer: "",
      selectedSource: "",
      page: 0,
    });
  });

  it("shows scanning turned off instead of 'everything looks good' when sampling is 0%", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 42 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-1/") {
        return Promise.resolve({
          data: {
            result: { id: "p-1", name: "Support bot", sampling_rate: 0 },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    expect(
      await screen.findByText("Scanning is turned off (0% sampling)"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No errors — everything looks good!"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Turn on scanning" }),
    ).toBeInTheDocument();
  });

  it("shows 'Scanning incoming traces' when sampling is active and traces exist", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "React agent", last_30_days_vol: 929 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-1/") {
        return Promise.resolve({
          data: {
            result: { id: "p-1", name: "React agent", sampling_rate: 0.2 },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    expect(
      await screen.findByText("Scanning incoming traces"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("error-feed-scanning-active")).toHaveTextContent(
      "20% sampling",
    );
    expect(
      screen.queryByText("No errors — everything looks good!"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  it("still shows scanning turned off when scoped to a single 0%-sampling project", async () => {
    useErrorFeedStore.setState({ selectedProject: "p-1" });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 10 },
      { id: "p-2", name: "Billing bot", last_30_days_vol: 5 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-1/") {
        return Promise.resolve({
          data: {
            result: { id: "p-1", name: "Support bot", sampling_rate: 0 },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    expect(
      await screen.findByText("Scanning is turned off (0% sampling)"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No errors match your filters"),
    ).not.toBeInTheDocument();
  });

  it("shows filtered empty copy when an attribute filter is active", async () => {
    useErrorFeedStore.setState({ selectedStatus: "escalating" });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 10 },
    ]);
    axiosGet.mockResolvedValue(emptyFeed);

    renderPage();

    expect(
      await screen.findByText("No errors match your filters"),
    ).toBeInTheDocument();
  });

  it("derives clean state when sampling metadata is unavailable", () => {
    expect(
      deriveScanEmptyState({
        scopedProjects: [{ value: "p-1", label: "Support bot" }],
        projectDetails: [
          {
            id: "p-1",
            name: "Support bot",
            samplingRate: null,
            last30DaysVol: null,
          },
        ],
      }).kind,
    ).toBe(SCAN_EMPTY_KIND.CLEAN);
  });
});
