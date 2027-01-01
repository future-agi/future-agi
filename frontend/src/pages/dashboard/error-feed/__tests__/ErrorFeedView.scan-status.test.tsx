import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import {
  deriveScanEmptyState,
  SCAN_EMPTY_KIND,
} from "src/api/errorFeed/scanStatus";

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

describe("ErrorFeedView scanning status empty states", () => {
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
      timeRange: "30",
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
      "Scanning is on (20% sampling) for React agent. No issues have been surfaced from recent traces yet.",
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

  it("keeps scanning off visible for a time-only range", async () => {
    useErrorFeedStore.setState({ timeRange: "1" });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "React agent", last_30_days_vol: 929 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-1/") {
        return Promise.resolve({
          data: {
            result: { id: "p-1", name: "React agent", sampling_rate: 0 },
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
      screen.getByRole("button", { name: "Turn on scanning" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No errors match your filters"),
    ).not.toBeInTheDocument();
  });

  it("uses window copy for active scanning in a narrowed range", async () => {
    useErrorFeedStore.setState({ timeRange: "1" });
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
      await screen.findByText("No errors found in the last 24 hours"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Scanning incoming traces"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("No errors match your filters"),
    ).not.toBeInTheDocument();
  });

  it("uses generic copy for All time with active scanning", async () => {
    useErrorFeedStore.setState({ timeRange: "" });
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

    expect(await screen.findByText("No errors found")).toBeInTheDocument();
    expect(
      screen.queryByText("Scanning incoming traces"),
    ).not.toBeInTheDocument();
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

  it("holds skeleton rows while project sampling status loads so reassuring copy never flashes", async () => {
    let resolveDetail!: (value: unknown) => void;
    const pendingDetail = new Promise((resolve) => {
      resolveDetail = resolve;
    });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 12 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-1/") return pendingDetail;
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(
      screen.queryByText("No errors — everything looks good!"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("No errors match your filters"),
    ).not.toBeInTheDocument();

    resolveDetail({
      data: { result: { id: "p-1", name: "Support bot", sampling_rate: 0 } },
    });

    expect(
      await screen.findByText("Scanning is turned off (0% sampling)"),
    ).toBeInTheDocument();
  });

  it("fails open to clean when a detail read errors or org projects are truncated past the cap", () => {
    expect(
      deriveScanEmptyState({
        scopedProjects: [
          { value: "p-1", label: "Bot 1" },
          { value: "p-2", label: "Bot 2" },
        ],
        projectDetails: [
          { id: "p-1", name: "Bot 1", samplingRate: 0, last30DaysVol: 10 },
          { id: "p-2", name: "Bot 2", samplingRate: null, last30DaysVol: 10 },
        ],
        hasError: true,
      }).kind,
    ).toBe(SCAN_EMPTY_KIND.CLEAN);

    expect(
      deriveScanEmptyState({
        scopedProjects: Array.from({ length: 12 }, (_, idx) => ({
          value: `p-${idx}`,
          label: `Bot ${idx}`,
        })),
        projectDetails: Array.from({ length: 10 }, (_, idx) => ({
          id: `p-${idx}`,
          name: `Bot ${idx}`,
          samplingRate: 0,
          last30DaysVol: 5,
        })),
        truncated: true,
      }).kind,
    ).toBe(SCAN_EMPTY_KIND.CLEAN);
  });

  it("uses mixed-state copy when active projects have 0 traces and multiple traced projects have 0% sampling", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-active", name: "Active bot", last_30_days_vol: 0 },
      { id: "p-off-1", name: "Off bot 1", last_30_days_vol: 40 },
      { id: "p-off-2", name: "Off bot 2", last_30_days_vol: 15 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-active/") {
        return Promise.resolve({
          data: {
            result: { id: "p-active", name: "Active bot", sampling_rate: 0.2 },
          },
        });
      }
      if (url === "/tracer/project/p-off-1/") {
        return Promise.resolve({
          data: {
            result: { id: "p-off-1", name: "Off bot 1", sampling_rate: 0 },
          },
        });
      }
      if (url === "/tracer/project/p-off-2/") {
        return Promise.resolve({
          data: {
            result: { id: "p-off-2", name: "Off bot 2", sampling_rate: 0 },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    expect(
      await screen.findByTestId("error-feed-scanning-off"),
    ).toHaveTextContent(
      "2 projects with recent traces have 0% sampling. Turn on sampling to start detecting issues there.",
    );
    expect(screen.getByRole("link", { name: "Sampling docs" })).toHaveAttribute(
      "href",
      "https://docs.futureagi.com/docs/error-feed/guides/turn-on-error-feed",
    );
  });

  it("scopes scan status checks to all selected comma-joined projects", async () => {
    useErrorFeedStore.setState({ selectedProject: "p-1,p-2" });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 10 },
      { id: "p-2", name: "Billing bot", last_30_days_vol: 5 },
      { id: "p-3", name: "Unused bot", last_30_days_vol: 20 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/feed/issues/stats/") {
        return Promise.resolve({ data: { status: true, result: {} } });
      }
      if (url === "/tracer/project/p-1/") {
        return Promise.resolve({
          data: { result: { id: "p-1", name: "Support bot", sampling_rate: 0 } },
        });
      }
      if (url === "/tracer/project/p-2/") {
        return Promise.resolve({
          data: { result: { id: "p-2", name: "Billing bot", sampling_rate: 0 } },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    expect(
      await screen.findByText("Scanning is turned off (0% sampling)"),
    ).toBeInTheDocument();
  });

  it("requests include_has_traces and shows scanning state when last_30_days_vol is 0", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: 0 },
    ]);
    axiosGet.mockImplementation(
      (url: string, config?: { params?: Record<string, unknown> }) => {
        if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
        if (url === "/tracer/project/p-1/") {
          return Promise.resolve({
            data: {
              result: {
                id: "p-1",
                name: "Support bot",
                sampling_rate: 0.2,
                ...(config?.params?.include_has_traces === true
                  ? { has_traces: true }
                  : {}),
              },
            },
          });
        }
        return Promise.reject(new Error(`Unexpected GET ${url}`));
      },
    );

    renderPage();

    expect(
      await screen.findByText("Scanning incoming traces"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No errors — everything looks good!"),
    ).not.toBeInTheDocument();
    const detailCall = axiosGet.mock.calls.find(
      ([url]) => url === "/tracer/project/p-1/",
    );
    expect(detailCall?.[1]).toEqual(
      expect.objectContaining({
        params: { include_has_traces: true },
      }),
    );
  });

  it("requests include_has_traces and shows scanning state when last_30_days_vol is null", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Support bot", last_30_days_vol: null },
    ]);
    axiosGet.mockImplementation(
      (url: string, config?: { params?: Record<string, unknown> }) => {
        if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
        if (url === "/tracer/project/p-1/") {
          return Promise.resolve({
            data: {
              result: {
                id: "p-1",
                name: "Support bot",
                sampling_rate: 0.2,
                ...(config?.params?.include_has_traces === true
                  ? { has_traces: true }
                  : {}),
              },
            },
          });
        }
        return Promise.reject(new Error(`Unexpected GET ${url}`));
      },
    );

    renderPage();

    expect(
      await screen.findByText("Scanning incoming traces"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No errors — everything looks good!"),
    ).not.toBeInTheDocument();
    const detailCall = axiosGet.mock.calls.find(
      ([url]) => url === "/tracer/project/p-1/",
    );
    expect(detailCall?.[1]).toEqual(
      expect.objectContaining({
        params: { include_has_traces: true },
      }),
    );
  });

  it("does not request include_has_traces when last_30_days_vol is already positive", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "React agent", last_30_days_vol: 929 },
    ]);
    axiosGet.mockImplementation((url: string) => {
      if (url === "/tracer/feed/issues/") return Promise.resolve(emptyFeed);
      if (url === "/tracer/project/p-1/") {
        return Promise.resolve({
          data: {
            result: {
              id: "p-1",
              name: "React agent",
              sampling_rate: 0.2,
            },
          },
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderPage();

    expect(
      await screen.findByText("Scanning incoming traces"),
    ).toBeInTheDocument();
    const detailCall = axiosGet.mock.calls.find(
      ([url]) => url === "/tracer/project/p-1/",
    );
    expect(detailCall?.[1]?.params).toBeUndefined();
  });
});
