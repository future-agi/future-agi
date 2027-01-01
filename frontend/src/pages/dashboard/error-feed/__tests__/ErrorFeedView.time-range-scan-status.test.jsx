import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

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
      projectExperimentDetail: (id) => `/tracer/project/${id}/`,
      updateProject: "/tracer/project/update_project_name/",
    },
  },
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects,
}));
vi.mock("src/api/errorFeed/alerts", () => ({
  useErrorFeedAlerts: () => ({ data: [], isError: false, isLoading: false }),
}));
vi.mock("src/api/integrations", () => ({
  useIntegrationConnections: () => ({
    data: [],
    isError: false,
    isLoading: false,
  }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "organization-1" }),
}));
vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...(await importOriginal()),
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
}));

import ErrorFeedView from "../ErrorFeedView";
import {
  DEFAULT_TIME_RANGE,
  selectHasAttributeFilters,
  useErrorFeedStore,
} from "../store";

const emptyFeed = {
  data: { status: true, result: { data: [], total: 0, limit: 25, offset: 0 } },
};

const defaultState = {
  searchQuery: "",
  selectedProject: "",
  selectedEnvironment: "",
  selectedStatus: "",
  selectedSeverity: "",
  selectedErrorType: "",
  selectedFixLayer: "",
  selectedSource: "",
  timeRange: DEFAULT_TIME_RANGE,
  page: 0,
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

const mockScanningOff = () => {
  fetchAllObserveProjects.mockResolvedValue([
    { id: "p-1", name: "Support bot", last_30_days_vol: 42 },
  ]);
  axiosGet.mockImplementation((url) => {
    if (url === "/tracer/project/p-1/") {
      return Promise.resolve({
        data: {
          result: { id: "p-1", name: "Support bot", sampling_rate: 0 },
        },
      });
    }
    return Promise.resolve(emptyFeed);
  });
};

describe("Error Feed time range and scan status", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useErrorFeedStore.setState(defaultState);
  });

  it("returns false for the default state", () => {
    expect(selectHasAttributeFilters(defaultState)).toBe(false);
  });

  it("returns false when only the time range changes", () => {
    expect(selectHasAttributeFilters({ ...defaultState, timeRange: "7" })).toBe(
      false,
    );
  });

  it.each([
    ["searchQuery", "timeout"],
    ["selectedEnvironment", "production"],
    ["selectedStatus", "escalating"],
    ["selectedSeverity", "critical"],
    ["selectedErrorType", "ToolError"],
    ["selectedFixLayer", "tools"],
    ["selectedSource", "scanner"],
  ])("returns true for the %s attribute filter", (key, value) => {
    expect(selectHasAttributeFilters({ ...defaultState, [key]: value })).toBe(
      true,
    );
  });

  it("shows scanning turned off for the default time range", async () => {
    mockScanningOff();

    renderPage();

    expect(
      await screen.findByText("Scanning is turned off (0% sampling)"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Turn on scanning" }),
    ).toBeInTheDocument();
  });

  it("keeps scanning off visible for a non-default range", async () => {
    useErrorFeedStore.setState({ timeRange: "7" });
    mockScanningOff();

    renderPage();

    expect(
      await screen.findByText("Scanning is turned off (0% sampling)"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Turn on scanning" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No errors match your filters"),
    ).not.toBeInTheDocument();
  });

  it("shows the filtered empty state for an attribute filter", async () => {
    useErrorFeedStore.setState({ selectedSeverity: "critical" });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 42 },
    ]);
    axiosGet.mockResolvedValue(emptyFeed);

    renderPage();

    expect(
      await screen.findByText("No errors match your filters"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Scanning is turned off (0% sampling)"),
    ).not.toBeInTheDocument();
    expect(axiosGet.mock.calls.map(([url]) => url)).not.toContain(
      "/tracer/project/p-1/",
    );
  });
});
