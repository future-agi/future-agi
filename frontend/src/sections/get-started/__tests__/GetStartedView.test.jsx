/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, act, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";

// The setup-status request; each test sets its response.
const getTabs = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => getTabs(...args) },
  endpoints: { getStarted: { getTabs: "/accounts/first-checks/" } },
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ user: {} }) }));
const orgState = { currentOrganizationId: "org-1", isReady: undefined };
const workspaceState = { currentWorkspaceId: "ws-1" };
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => orgState,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspaceState,
}));
const trackEvent = vi.fn();
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: (...args) => trackEvent(...args),
  Events: { demoVideoPageLoaded: "demo_video_page_loaded" },
  PropertyName: { status: "status" },
}));
const trackPostHogEvent = vi.fn();
vi.mock("src/utils/PostHog/posthog", () => ({
  trackPostHogEvent: (...args) => trackPostHogEvent(...args),
}));
// URL tab state, kept in React state the way the real hook keeps it in the URL.
const tabWrites = vi.fn();
vi.mock("src/routes/hooks", async () => {
  const React = await import("react");
  return {
    useSearchParams: (defaults = {}) => {
      const [value, setValue] = React.useState(defaults);
      return [
        value,
        (next) => {
          tabWrites(next);
          setValue((previous) => ({ ...previous, ...next }));
        },
      ];
    },
  };
});
let pickTab = null;
vi.mock("../setup-steps/SetupStepsView", () => ({
  default: ({ currentLabel, setCurrentLabel }) => {
    pickTab = setCurrentLabel;
    return <div data-testid="setup-steps">tab:{currentLabel}</div>;
  },
}));
vi.mock("../GetStartedHeaderView", () => ({ default: () => <div /> }));
vi.mock("../try-out-features/TryOutFeatures", () => ({ default: () => <div /> }));

import GetStartedView from "../GetStartedView";

const status = (overrides = {}) => ({
  data: {
    result: {
      keys: false,
      dataset: false,
      evaluation: false,
      experiment: false,
      observe: false,
      invite: false,
      ...overrides,
    },
  },
});

const makeClient = (overrides = {}) =>
  new QueryClient({
    defaultOptions: {
      queries: {
        retryDelay: 0,
        ...overrides,
      },
    },
  });

function renderView(client) {
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <GetStartedView />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("GetStartedView setup steps", () => {
  beforeEach(() => {
    getTabs.mockReset();
    trackEvent.mockReset();
    trackPostHogEvent.mockReset();
    tabWrites.mockReset();
    orgState.currentOrganizationId = "org-1";
    orgState.isReady = undefined;
    workspaceState.currentWorkspaceId = "ws-1";
    pickTab = null;
    sessionStorage.clear();
  });

  const originalLocation = window.location;
  const stubReload = () => {
    const reload = vi.fn();
    // jsdom cannot reload; swap in a location whose reload is a spy.
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: { href: "http://localhost/", reload },
    });
    return reload;
  };

  afterEach(() => {
    vi.useRealTimers();
    Object.defineProperty(window, "location", {
      configurable: true,
      writable: true,
      value: originalLocation,
    });
  });

  it("renders steps, not an error, when the status is already cached", async () => {
    const client = makeClient();
    client.setQueryData(
      ["get-started", "first-checks", "org-1", "ws-1"],
      status({ observe: true }),
    );
    getTabs.mockResolvedValue(status({ observe: true }));
    renderView(client);
    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:createFirstDataset",
    );
    expect(screen.queryByText("We couldn't load your setup steps")).toBeNull();
  });

  it("opens the first incomplete step once the status loads", async () => {
    const client = makeClient();
    getTabs.mockResolvedValue(status({ observe: true, dataset: true }));
    renderView(client);
    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:createFirstEvaluation",
    );
    expect(screen.queryByText("We couldn't load your setup steps")).toBeNull();
    expect(getTabs).toHaveBeenCalledWith(
      "/accounts/first-checks/",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("keeps a tab the user picks when the view re-renders", async () => {
    const client = makeClient();
    getTabs.mockResolvedValue(status());
    const view = renderView(client);
    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:SetupObsabilityInApplication",
    );
    act(() => pickTab("inviteTeamMembers"));
    view.rerender(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <GetStartedView />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("setup-steps")).toHaveTextContent(
      "tab:inviteTeamMembers",
    );
  });

  it("announces the page once and offers the demo only to a new account", async () => {
    const client = makeClient();
    getTabs.mockResolvedValue(status());
    const view = renderView(client);
    await screen.findByTestId("setup-steps");
    view.rerender(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <GetStartedView />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(trackEvent).toHaveBeenCalledTimes(1));
    expect(sessionStorage.getItem("videoShows")).toBe("yes");
  });

  it("retries transient failures automatically before showing an error", async () => {
    const client = makeClient();
    getTabs
      .mockRejectedValueOnce({ statusCode: 503 })
      .mockRejectedValueOnce({ transportCode: "ERR_NETWORK" })
      .mockResolvedValueOnce(status({ observe: true }));

    renderView(client);

    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:createFirstDataset",
    );
    expect(getTabs).toHaveBeenCalledTimes(3);
    expect(screen.queryByText("We couldn't load your setup steps")).toBeNull();
    expect(trackPostHogEvent).not.toHaveBeenCalledWith(
      "get_started_setup_status_failed",
      expect.anything(),
    );
  });

  it("shows the error card without automatic retries on 403/404 and hides raw backend messages", async () => {
    const client = makeClient();
    getTabs.mockRejectedValue({
      statusCode: 403,
      error: "Raw internal backend refusal details",
    });

    renderView(client);

    expect(
      await screen.findByText("We couldn't load your setup steps"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("If this keeps happening, contact your admin."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("This is usually temporary. Try again in a moment."),
    ).toBeNull();
    expect(
      screen.queryByText("Raw internal backend refusal details"),
    ).toBeNull();
    expect(getTabs).toHaveBeenCalledTimes(1);

    await waitFor(() =>
      expect(trackPostHogEvent).toHaveBeenCalledWith(
        "get_started_setup_status_failed",
        expect.objectContaining({
          status_code: 403,
          transport_code: null,
          attempt: 1,
          retry_click_count: 0,
          ms_since_page_load: expect.any(Number),
        }),
      ),
    );
    const payload = trackPostHogEvent.mock.calls[0][1];
    expect(Object.keys(payload).sort()).toEqual([
      "attempt",
      "ms_since_page_load",
      "retry_click_count",
      "status_code",
      "transport_code",
    ]);
  });

  it("disables Retry while a retry is in flight, ignores extra clicks, and reports recovery", async () => {
    const client = makeClient();
    let resolveRetry;
    getTabs
      .mockRejectedValueOnce({ transportCode: "ERR_NETWORK" })
      .mockRejectedValueOnce({ transportCode: "ERR_NETWORK" })
      .mockRejectedValueOnce({ transportCode: "ERR_NETWORK" })
      .mockRejectedValueOnce({ transportCode: "ERR_NETWORK" })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );

    renderView(client);

    expect(
      await screen.findByText("We couldn't load your setup steps"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Check your connection, then try again."),
    ).toBeInTheDocument();
    expect(getTabs).toHaveBeenCalledTimes(4);
    expect(trackPostHogEvent).toHaveBeenCalledTimes(1);

    const retryBtn = screen.getByRole("button", { name: "Retry" });
    fireEvent.click(retryBtn);
    await waitFor(() => {
      expect(retryBtn).toBeDisabled();
      expect(retryBtn).toHaveAttribute("aria-busy", "true");
    });
    expect(getTabs).toHaveBeenCalledTimes(5);

    // Extra clicks while in flight do not start another request.
    fireEvent.click(retryBtn);
    fireEvent.click(retryBtn);
    expect(getTabs).toHaveBeenCalledTimes(5);

    act(() => resolveRetry(status({ observe: true })));

    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:createFirstDataset",
    );
    await waitFor(() =>
      expect(trackPostHogEvent).toHaveBeenCalledWith(
        "get_started_setup_status_recovered",
        { attempts: expect.any(Number) },
      ),
    );
  });

  it("scopes the query to org and workspace and refetches on workspace switch", async () => {
    const client = makeClient();
    getTabs
      .mockResolvedValueOnce(status({ observe: false }))
      .mockResolvedValueOnce(status({ observe: true, dataset: true }));

    const view = renderView(client);
    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:SetupObsabilityInApplication",
    );
    expect(getTabs).toHaveBeenCalledTimes(1);

    workspaceState.currentWorkspaceId = "ws-2";
    view.rerender(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <GetStartedView />
        </QueryClientProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId("setup-steps")).toHaveTextContent(
      "tab:createFirstEvaluation",
    );
    expect(getTabs).toHaveBeenCalledTimes(2);
  });

  it("waits for organization context and shows ORG_NOT_READY fallback after 10s", async () => {
    vi.useFakeTimers();
    orgState.currentOrganizationId = null;
    const client = makeClient();
    getTabs.mockResolvedValue(status());

    renderView(client);

    expect(getTabs).not.toHaveBeenCalled();
    expect(screen.queryByText("We couldn't load your setup steps")).toBeNull();

    await act(async () => {
      vi.advanceTimersByTime(10_000);
    });

    expect(
      screen.getByText("We couldn't load your setup steps"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Check your connection, then try again."),
    ).toBeInTheDocument();
    expect(getTabs).not.toHaveBeenCalled();
    expect(trackPostHogEvent).toHaveBeenCalledWith(
      "get_started_setup_status_failed",
      expect.objectContaining({
        status_code: null,
        transport_code: "ORG_NOT_READY",
        attempt: 0,
        retry_click_count: 0,
        ms_since_page_load: expect.any(Number),
      }),
    );

    // Retry has no organization to refetch for, so it reloads the page to
    // seed the organization again.
    const reload = stubReload();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(getTabs).not.toHaveBeenCalled();
  });

  it("shows ORG_NOT_READY at once when the organization context is ready without an organization", async () => {
    vi.useFakeTimers();
    orgState.currentOrganizationId = null;
    orgState.isReady = true;
    const client = makeClient();
    getTabs.mockResolvedValue(status());

    renderView(client);

    expect(
      screen.getByText("We couldn't load your setup steps"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Check your connection, then try again."),
    ).toBeInTheDocument();
    expect(getTabs).not.toHaveBeenCalled();
    await act(async () => {});
    expect(trackPostHogEvent).toHaveBeenCalledWith(
      "get_started_setup_status_failed",
      expect.objectContaining({
        status_code: null,
        transport_code: "ORG_NOT_READY",
        attempt: 0,
      }),
    );

    const reload = stubReload();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(reload).toHaveBeenCalledTimes(1);
  });
});
