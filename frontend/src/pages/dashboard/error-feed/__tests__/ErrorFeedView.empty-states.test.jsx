import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import { focusManager } from "@tanstack/react-query";

// TH-8209: Error Feed page state precedence with a real QueryClient and the
// real hooks; only the transport (axios + the Observe catalog loader) is
// replaced. The page must tell "no Observe projects" apart from "no errors"
// and from a failed read.
const { axiosGet, fetchAllObserveProjects, useErrorFeedStats } = vi.hoisted(
  () => ({
    axiosGet: vi.fn(),
    fetchAllObserveProjects: vi.fn(),
    useErrorFeedStats: vi.fn(() => ({
      data: null,
      isError: false,
      isLoading: false,
    })),
  }),
);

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
// Partial: the filter panel reaches the app snackbar, which styles notistack's MaterialDesignContent.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
// The settings button's context hooks; their providers import the real snackbar.
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "organization-1" }),
}));
// The rows' epoch icons, stats, and alerts banner read their own endpoints;
// these tests count feed list reads only.
vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...(await importOriginal()),
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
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
vi.mock("src/api/errorFeed/error-feed", async (importOriginal) => ({
  ...(await importOriginal()),
  useErrorFeedStats,
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import ErrorFeedView from "../ErrorFeedView";
import { useErrorFeedStore } from "../store";

const NO_PROJECTS_TITLE = "No Observe projects in this workspace.";
const NO_ERRORS_TITLE = "No errors found in the last 30 days";
const NO_MATCH_TITLE = "No errors match your filters";
const FEED_FAILED_TITLE = "Couldn't load the Error Feed";

const emptyPage = {
  data: { status: true, result: { data: [], total: 0, limit: 25, offset: 0 } },
};

const rowPage = {
  data: {
    status: true,
    result: {
      total: 1,
      limit: 25,
      offset: 0,
      data: [
        {
          cluster_id: "c-1",
          error: { name: "Tool call failed", type: "ToolError" },
          source: "scanner",
          severity: "high",
          status: "escalating",
          trace_count: 3,
          users_affected: 1,
          fix_layer: "tools",
          trends: [],
          events_7d: 0,
          last_seen: new Date().toISOString(),
        },
      ],
    },
  },
};

const feedError = () =>
  Object.assign(new Error("forbidden"), {
    statusCode: 403,
    result: "User not associated with an organization",
  });

const renderPage = (role) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <QueryClientProvider client={queryClient}>
        <ErrorFeedView />
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
};

// No alert is active here. The server refuses a Viewer's new alert.
describe("ErrorFeedView alert buttons", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState({}, "", "/dashboard/error-feed");
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(emptyPage);
  });
  const setUpBySlackOrEmail = () =>
    screen.getByRole("button", { name: "Set up Slack / email alert" });

  it("opens the rules, not the form, for a Viewer", async () => {
    renderPage("workspace_viewer");
    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: "Set up alerts" })).toBeNull();
    expect(setUpBySlackOrEmail()).toBeDisabled();
    expect(
      screen.getByLabelText(
        "Viewers can't create alerts. Ask a workspace admin for Member access.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Alerts" }));
    expect(window.location.pathname).toBe("/dashboard/error-feed/alerts");
    expect(window.location.search).toBe("");
  });

  it("opens the form for a Member", async () => {
    renderPage("workspace_member");
    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();

    expect(setUpBySlackOrEmail()).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Set up alerts" }));
    expect(window.location.search).toBe("?create=1");
  });
});

describe("ErrorFeedView empty and failure states", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useErrorFeedStore.setState({
      searchQuery: "",
      selectedProject: "",
      selectedStatus: "",
      selectedSeverity: "",
      selectedFixLayer: "",
      selectedSource: "",
      timeRange: "30",
      page: 0,
    });
  });

  it("shows the no-projects state when the Observe catalog and the feed are both empty", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(emptyPage);

    renderPage();

    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /open observe/i })).toHaveAttribute(
      "href",
      "/dashboard/observe",
    );
    // The feed request is still made; the page never infers emptiness from
    // the picker alone.
    expect(axiosGet).toHaveBeenCalledWith(
      "/tracer/feed/issues/",
      expect.objectContaining({ params: expect.any(Object) }),
    );
  });

  it("keeps the regular no-errors copy when projects exist and the feed is empty", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Checkout bot" },
    ]);
    axiosGet.mockResolvedValue(emptyPage);

    renderPage();

    expect(await screen.findByText(NO_ERRORS_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
  });

  it.each([
    ["1", "last 24 hours"],
    ["7", "last 7 days"],
  ])(
    "keeps the time-range empty state unfiltered for %s days",
    async (timeRange, windowLabel) => {
      useErrorFeedStore.setState({ timeRange });
      fetchAllObserveProjects.mockResolvedValue([
        { id: "p-1", name: "Checkout bot" },
      ]);
      axiosGet.mockResolvedValue(emptyPage);

      renderPage();

      expect(
        await screen.findByText(`No errors found in the ${windowLabel}`),
      ).toBeInTheDocument();
      expect(screen.queryByText(NO_MATCH_TITLE)).not.toBeInTheDocument();
      expect(axiosGet).toHaveBeenCalledWith(
        "/tracer/feed/issues/",
        expect.objectContaining({
          params: expect.objectContaining({
            time_range_days: Number(timeRange),
          }),
        }),
      );
    },
  );

  it("lets feed rows win over an empty project picker", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(rowPage);

    renderPage();

    expect(await screen.findByText("Tool call failed")).toBeInTheDocument();
    expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
  });

  it("shows a visible failure with retry instead of success copy when the feed read fails", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockRejectedValueOnce(feedError()).mockResolvedValue(emptyPage);

    renderPage();

    expect(await screen.findByText(FEED_FAILED_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /retry/i }));

    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    await waitFor(() => expect(axiosGet).toHaveBeenCalledTimes(2));
  });

  it.each([
    ["missing list fields", { data: { status: true, result: {} } }],
    ["missing result", { data: { status: true } }],
    [
      "invalid total",
      { data: { status: true, result: { data: [], total: "0" } } },
    ],
  ])(
    "retries a malformed 200 with %s and displays recovered rows",
    async (_label, response) => {
      fetchAllObserveProjects.mockResolvedValue([]);
      axiosGet.mockResolvedValueOnce(response).mockResolvedValue(rowPage);

      renderPage();

      expect(await screen.findByText(FEED_FAILED_TITLE)).toBeInTheDocument();
      expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
      expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
      expect(axiosGet).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole("button", { name: /retry/i }));

      await waitFor(() => expect(axiosGet).toHaveBeenCalledTimes(2));
      expect(await screen.findByText("Tool call failed")).toBeInTheDocument();
      expect(screen.queryByText(FEED_FAILED_TITLE)).not.toBeInTheDocument();
      expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
      expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
    },
  );

  it("does not call an empty feed 'no projects' while the catalog read failed", async () => {
    fetchAllObserveProjects.mockRejectedValue(new Error("catalog down"));
    axiosGet.mockResolvedValue(emptyPage);

    renderPage();

    expect(await screen.findByText(FEED_FAILED_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
  });

  it("recovers both reads when the catalog fails and the feed returns a malformed 200", async () => {
    fetchAllObserveProjects
      .mockRejectedValueOnce(new Error("catalog down"))
      .mockResolvedValue([]);
    axiosGet
      .mockResolvedValueOnce({ data: { status: true, result: {} } })
      .mockResolvedValue(emptyPage);

    renderPage();

    expect(await screen.findByText(FEED_FAILED_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /retry/i }));

    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledTimes(2);
    expect(fetchAllObserveProjects).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(FEED_FAILED_TITLE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
  });

  it("keeps the no-projects state when a non-project filter is applied", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(emptyPage);

    renderPage();
    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /filter/i }));
    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    fireEvent.click(
      document.querySelector('[data-filter-property-option="status"]'),
    );
    fireEvent.click(
      document.querySelector('[data-filter-value-trigger="status"]'),
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Escalating" }));

    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
    await waitFor(() =>
      expect(axiosGet).toHaveBeenCalledWith(
        "/tracer/feed/issues/",
        expect.objectContaining({
          params: expect.objectContaining({ status: "escalating" }),
        }),
      ),
    );
  });

  it("leaves the no-projects state without a reload once a project exists", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(emptyPage);

    const { unmount } = renderPage();
    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    unmount();

    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Checkout bot" },
    ]);
    axiosGet.mockResolvedValue(rowPage);

    renderPage();

    expect(await screen.findByText("Tool call failed")).toBeInTheDocument();
    expect(screen.queryByText(NO_PROJECTS_TITLE)).not.toBeInTheDocument();
  });

  it("refetches on focus without a toast when both reads still succeed", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(emptyPage);

    renderPage();
    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    const callsBeforeFocus = axiosGet.mock.calls.length;
    focusManager.setFocused(false);
    focusManager.setFocused(true);

    await waitFor(() =>
      expect(axiosGet.mock.calls.length).toBeGreaterThan(callsBeforeFocus),
    );
    expect(await screen.findByText(NO_PROJECTS_TITLE)).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("asks the status-tab counts for the same time window as the list", async () => {
    fetchAllObserveProjects.mockResolvedValue([]);
    axiosGet.mockResolvedValue(rowPage);
    const listParams = () => {
      const calls = axiosGet.mock.calls.filter(
        ([url]) => url === "/tracer/feed/issues/",
      );
      return calls.at(-1)[1].params;
    };
    const statsParams = () => useErrorFeedStats.mock.calls.at(-1)[0];

    renderPage();
    expect(await screen.findByText("Tool call failed")).toBeInTheDocument();
    expect(statsParams()).toEqual({ time_range_days: 30 });
    expect(listParams().time_range_days).toBe(30);

    act(() => {
      useErrorFeedStore.getState().setTimeRange("7");
    });

    await waitFor(() => expect(listParams().time_range_days).toBe(7));
    expect(statsParams()).toEqual({ time_range_days: 7 });
  });

  it("clamps page back to the last page when the list shrinks under the current offset", async () => {
    useErrorFeedStore.setState({
      selectedStatus: "for_review",
      page: 1,
      pageSize: 10,
    });
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-1", name: "Checkout bot" },
    ]);
    const tenRows = Array.from({ length: 10 }, (_, i) => ({
      cluster_id: `c-${i + 1}`,
      error: { name: `Issue ${i + 1}`, type: "ToolError" },
      source: "scanner",
      severity: "high",
      status: "for_review",
      trace_count: 2,
      users_affected: 1,
      fix_layer: "tools",
      trends: [],
      events_7d: 0,
      last_seen: new Date().toISOString(),
    }));
    axiosGet.mockImplementation(async (_url, config) => {
      if (config?.params?.offset === 10) {
        return {
          data: {
            status: true,
            result: { data: [], total: 10, limit: 10, offset: 10 },
          },
        };
      }
      return {
        data: {
          status: true,
          result: { data: tenRows, total: 10, limit: 10, offset: 0 },
        },
      };
    });

    renderPage();

    expect(await screen.findByText("Issue 1")).toBeInTheDocument();
    expect(screen.getByText("Issue 10")).toBeInTheDocument();
    expect(useErrorFeedStore.getState().page).toBe(0);
    expect(screen.queryByText(NO_MATCH_TITLE)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
    expect(screen.getByText(/1[–-]10 of 10/)).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledWith(
      "/tracer/feed/issues/",
      expect.objectContaining({
        params: expect.objectContaining({ offset: 0 }),
      }),
    );
  });
});
