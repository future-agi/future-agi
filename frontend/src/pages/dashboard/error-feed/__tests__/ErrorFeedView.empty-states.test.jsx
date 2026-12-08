import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import { focusManager } from "@tanstack/react-query";

// TH-8209: Error Feed page state precedence with a real QueryClient and the
// real hooks; only the transport (axios + the Observe catalog loader) is
// replaced. The page must tell "no Observe projects" apart from "no errors"
// and from a failed read.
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
// The rows' epoch icons read their own endpoint; these tests count feed reads only.
vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...(await importOriginal()),
  useIssueEpochs: () => ({ jobs: {}, isError: false, isLoading: false }),
}));

import ErrorFeedView from "../ErrorFeedView";
import { useErrorFeedStore } from "../store";

const NO_PROJECTS_TITLE = "No Observe projects in this workspace.";
const NO_ERRORS_TITLE = "No errors — everything looks good!";
const NO_MATCHING_ERRORS_TITLE = "No errors match your filters";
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
      timeRange: "7",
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
    ["source", { selectedSource: "eval" }, { source: "eval" }],
    ["time range", { timeRange: "1" }, { time_range_days: 1 }],
    ["fix layer", { selectedFixLayer: "tools" }, { fix_layer: "tools" }],
  ])(
    "shows the filtered empty copy when a %s filter matches nothing",
    async (_label, storeState, params) => {
      fetchAllObserveProjects.mockResolvedValue([
        { id: "p-1", name: "Checkout bot" },
      ]);
      axiosGet.mockResolvedValue(emptyPage);
      useErrorFeedStore.setState(storeState);

      renderPage();

      expect(
        await screen.findByText(NO_MATCHING_ERRORS_TITLE),
      ).toBeInTheDocument();
      expect(screen.queryByText(NO_ERRORS_TITLE)).not.toBeInTheDocument();
      expect(axiosGet).toHaveBeenCalledWith(
        "/tracer/feed/issues/",
        expect.objectContaining({ params: expect.objectContaining(params) }),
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
});
