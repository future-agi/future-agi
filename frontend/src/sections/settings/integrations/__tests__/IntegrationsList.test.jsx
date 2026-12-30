import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import IntegrationsList from "../IntegrationsList";
import {
  GITHUB_INSTALL_MESSAGE,
  GITHUB_INSTALL_PENDING,
  GITHUB_INSTALL_WINDOW,
} from "../useGitHubInstallWindow";

const mockCompleteInstall = vi.fn();
const mockStartGitHubInstall = vi.fn();
const mockStartSlackInstall = vi.fn();
const mockCancelGitHubRequest = vi.fn();
let mockGitHubRequest = null;
let mockGitHubConnection = null;

vi.mock("src/api/integrations", () => ({
  integrationKeys: {
    all: ["integrations"],
    connections: () => ["integrations", "connections"],
  },
  useIntegrationConnections: () => ({
    data: [],
    isLoading: false,
    isError: false,
  }),
  useCompleteGitHubInstall: () => ({
    mutate: mockCompleteInstall,
    isPending: false,
  }),
  useGitHubInstallRequest: () => ({ data: mockGitHubRequest }),
  useGitHubConnection: () => ({ data: mockGitHubConnection }),
  useCancelGitHubInstallRequest: () => ({
    mutate: mockCancelGitHubRequest,
    isPending: false,
  }),
  useStartGitHubInstall: () => ({
    mutate: mockStartGitHubInstall,
    isPending: false,
  }),
  useStartSlackInstall: () => ({
    mutate: mockStartSlackInstall,
    isPending: false,
  }),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({
    role: "Owner",
    user: { organization_role: "Owner" },
  }),
}));

vi.mock("../AddIntegrationWizard", () => ({ default: () => null }));
vi.mock("../webhooks/WebhooksSection", () => ({
  default: ({ workspaceRouteId }) => (
    <div
      data-testid="webhooks-section"
      data-workspace-route-id={workspaceRouteId || ""}
    />
  ),
}));

const posted = [];

class RecordingChannel {
  postMessage(data) {
    posted.push(data);
  }

  close() {}
}

let closeWindow;

beforeEach(() => {
  vi.stubGlobal("BroadcastChannel", RecordingChannel);
  posted.length = 0;
  window.localStorage.clear();
  window.sessionStorage.clear();
  window.name = "";
  mockCompleteInstall.mockReset();
  mockStartGitHubInstall.mockReset();
  mockStartSlackInstall.mockReset();
  mockCancelGitHubRequest.mockReset();
  mockGitHubRequest = null;
  mockGitHubConnection = null;
  closeWindow = vi.spyOn(window, "close").mockImplementation(() => {});
});

afterEach(() => {
  closeWindow.mockRestore();
  window.name = "";
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

describe("IntegrationsList GitHub return", () => {
  it("keeps normal tab redirect and broadcasts a refresh after an abandoned popup", async () => {
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "abandoned-window", at: Date.now() }),
    );
    window.sessionStorage.setItem(
      "github-integration-return-to",
      "/dashboard/agents/connect",
    );
    mockCompleteInstall.mockImplementation((handoff, { onSuccess }) =>
      onSuccess({ data: { result: { outcome: "connected" } } }),
    );
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    renderWithRouter(
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/settings/integrations"
            element={<IntegrationsList />}
          />
          <Route
            path="/dashboard/agents/connect"
            element={<div data-testid="return-target">Connect</div>}
          />
        </Routes>
      </QueryClientProvider>,
      {
        route:
          "/dashboard/settings/integrations?github=complete&state=s&installation_id=1",
      },
    );

    await waitFor(() => expect(mockCompleteInstall).toHaveBeenCalled());
    expect(await screen.findByTestId("return-target")).toBeInTheDocument();
    expect(window.location.pathname + window.location.search).toBe(
      "/dashboard/agents/connect?github=connected",
    );
    expect(closeWindow).not.toHaveBeenCalled();
    expect(
      JSON.parse(window.localStorage.getItem(GITHUB_INSTALL_PENDING)).token,
    ).toBe("abandoned-window");
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["integrations", "connections"],
    });
    expect(posted).toContainEqual({
      type: GITHUB_INSTALL_MESSAGE,
      outcome: "connected",
    });
  });

  it("reports the pending install and closes when running inside the install popup", async () => {
    window.name = "";
    window.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, "popup-window");
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "popup-window", at: Date.now() }),
    );
    window.sessionStorage.setItem(
      "github-integration-return-to",
      "/dashboard/agents/connect",
    );
    mockCompleteInstall.mockImplementation((handoff, { onSuccess }) =>
      onSuccess({ data: { result: { outcome: "connected" } } }),
    );
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    renderWithRouter(
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/settings/integrations"
            element={<IntegrationsList />}
          />
          <Route
            path="/dashboard/agents/connect"
            element={<div data-testid="return-target">Connect</div>}
          />
        </Routes>
      </QueryClientProvider>,
      {
        route:
          "/dashboard/settings/integrations?github=complete&state=s&installation_id=1",
      },
    );

    await waitFor(() => expect(mockCompleteInstall).toHaveBeenCalled());
    expect(closeWindow).toHaveBeenCalled();
    expect(window.localStorage.getItem(GITHUB_INSTALL_PENDING)).toBeNull();
    expect(window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW)).toBeNull();
    expect(screen.queryByTestId("return-target")).not.toBeInTheDocument();
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["integrations", "connections"],
    });
    expect(posted).toContainEqual({
      type: GITHUB_INSTALL_MESSAGE,
      token: "popup-window",
      outcome: "connected",
    });
  });
});

const INTEGRATIONS_PATH = "/dashboard/settings/integrations";

// Values that are not plain in-app paths; the page must stay put for these.
const NOT_IN_APP_PATHS = [
  "/\\example.invalid",
  "/%09/example.invalid",
  "/%5Cexample.invalid",
  "//example.invalid",
  "https://example.invalid/dashboard",
];

const renderIntegrations = (route) =>
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <Routes>
        <Route path={INTEGRATIONS_PATH} element={<IntegrationsList />} />
        <Route
          path="/dashboard/error-feed/alerts"
          element={<div data-testid="return-target">Alerts</div>}
        />
        <Route
          path="/dashboard/agents/connect"
          element={<div data-testid="return-target">Connect</div>}
        />
        <Route path="*" element={<div data-testid="other-page">Other</div>} />
      </Routes>
    </QueryClientProvider>,
    { route },
  );

describe("IntegrationsList return path after an install", () => {
  it("returns to a stored in-app path after Slack connects", async () => {
    window.sessionStorage.setItem(
      "slack-integration-return-to",
      "/dashboard/error-feed/alerts",
    );

    renderIntegrations(`${INTEGRATIONS_PATH}?slack=connected`);

    expect(await screen.findByTestId("return-target")).toBeInTheDocument();
    expect(window.location.pathname + window.location.search).toBe(
      "/dashboard/error-feed/alerts?resume_alert=1",
    );
    expect(
      window.sessionStorage.getItem("slack-integration-return-to"),
    ).toBeNull();
  });

  it.each(NOT_IN_APP_PATHS)(
    "stays on the page and shows the Slack message for %j",
    async (stored) => {
      window.sessionStorage.setItem("slack-integration-return-to", stored);

      renderIntegrations(`${INTEGRATIONS_PATH}?slack=connected`);

      expect(
        await screen.findByText("Slack workspace connected successfully."),
      ).toBeInTheDocument();
      expect(window.location.pathname).toBe(INTEGRATIONS_PATH);
      expect(screen.queryByTestId("return-target")).not.toBeInTheDocument();
      expect(screen.queryByTestId("other-page")).not.toBeInTheDocument();
      expect(
        window.sessionStorage.getItem("slack-integration-return-to"),
      ).toBeNull();
    },
  );

  it.each(NOT_IN_APP_PATHS)(
    "stays on the page and shows the GitHub message for %j",
    async (stored) => {
      window.sessionStorage.setItem("github-integration-return-to", stored);
      mockCompleteInstall.mockImplementation((handoff, { onSuccess }) =>
        onSuccess({ data: { result: { outcome: "connected" } } }),
      );

      renderIntegrations(
        `${INTEGRATIONS_PATH}?github=complete&state=s&installation_id=1`,
      );

      await waitFor(() => expect(mockCompleteInstall).toHaveBeenCalled());
      expect(
        await screen.findByText("GitHub connected successfully."),
      ).toBeInTheDocument();
      expect(window.location.pathname).toBe(INTEGRATIONS_PATH);
      expect(screen.queryByTestId("return-target")).not.toBeInTheDocument();
      expect(screen.queryByTestId("other-page")).not.toBeInTheDocument();
      expect(
        window.sessionStorage.getItem("github-integration-return-to"),
      ).toBeNull();
    },
  );

  it("stores an in-app return_to when Slack starts", async () => {
    const query = new URLSearchParams({
      platform: "slack",
      return_to: "/dashboard/error-feed/alerts",
    });

    renderIntegrations(`${INTEGRATIONS_PATH}?${query}`);

    await waitFor(() => expect(mockStartSlackInstall).toHaveBeenCalled());
    expect(window.sessionStorage.getItem("slack-integration-return-to")).toBe(
      "/dashboard/error-feed/alerts",
    );
  });

  it("stores an in-app return_to and its query when GitHub starts", async () => {
    const target = "/dashboard/agents/connect?step=2&connectReady=github";
    const query = new URLSearchParams({
      platform: "github",
      return_to: target,
    });

    renderIntegrations(`${INTEGRATIONS_PATH}?${query}`);

    await waitFor(() => expect(mockStartGitHubInstall).toHaveBeenCalled());
    expect(window.sessionStorage.getItem("github-integration-return-to")).toBe(
      target,
    );
  });

  it.each(
    NOT_IN_APP_PATHS.flatMap((raw) => [
      ["slack", raw],
      ["github", raw],
    ]),
  )("does not store a %s return_to of %j", async (platform, raw) => {
    const query = new URLSearchParams({ platform, return_to: raw });

    renderIntegrations(`${INTEGRATIONS_PATH}?${query}`);

    const start =
      platform === "github" ? mockStartGitHubInstall : mockStartSlackInstall;
    await waitFor(() => expect(start).toHaveBeenCalled());
    expect(
      window.sessionStorage.getItem(`${platform}-integration-return-to`),
    ).toBeNull();
  });
});

describe("IntegrationsList GitHub install request", () => {
  const renderList = () =>
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <Routes>
          <Route
            path="/dashboard/settings/integrations"
            element={<IntegrationsList />}
          />
        </Routes>
      </QueryClientProvider>,
      { route: "/dashboard/settings/integrations" },
    );

  it("shows a pending request on the GitHub card and lets an admin cancel it", async () => {
    mockGitHubRequest = {
      requested: true,
      requested_at: new Date().toISOString(),
    };

    renderList();

    expect(screen.getByText("Connection requested")).toBeInTheDocument();
    expect(
      screen.getByText(/Waiting for a GitHub organization owner to approve/),
    ).toBeInTheDocument();
    screen.getByRole("button", { name: "Cancel request" }).click();
    await waitFor(() => expect(mockCancelGitHubRequest).toHaveBeenCalled());
    expect(mockStartGitHubInstall).not.toHaveBeenCalled();
  });

  it("shows the plain GitHub card when nothing is requested", () => {
    mockGitHubRequest = { requested: false, requested_at: null };

    renderList();

    expect(screen.queryByText("Connection requested")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Cancel request" }),
    ).not.toBeInTheDocument();
  });

  const githubCard = () =>
    screen.getByText("GitHub").closest('[role="button"]');

  it("does not start another install from a connected GitHub card", () => {
    mockGitHubConnection = { id: "conn-1", status: "active" };

    renderList();

    expect(screen.getByText("Active")).toBeInTheDocument();
    expect(githubCard()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(githubCard());
    expect(mockStartGitHubInstall).not.toHaveBeenCalled();
  });

  it("does not start a second request from a requested GitHub card", () => {
    mockGitHubRequest = {
      requested: true,
      requested_at: new Date().toISOString(),
    };

    renderList();

    expect(githubCard()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(githubCard());
    expect(mockStartGitHubInstall).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "Cancel request" }),
    ).toBeEnabled();
  });
});

describe("IntegrationsList Webhooks section", () => {
  it("mounts WebhooksSection on org settings", () => {
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <Routes>
          <Route
            path="/dashboard/settings/integrations"
            element={<IntegrationsList />}
          />
        </Routes>
      </QueryClientProvider>,
      { route: "/dashboard/settings/integrations" },
    );

    expect(screen.getByTestId("webhooks-section")).toHaveAttribute(
      "data-workspace-route-id",
      "",
    );
  });

  it("passes workspaceId to WebhooksSection on workspace settings", () => {
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <Routes>
          <Route
            path="/dashboard/settings/workspace/:workspaceId/integrations"
            element={<IntegrationsList />}
          />
        </Routes>
      </QueryClientProvider>,
      { route: "/dashboard/settings/workspace/ws-9/integrations" },
    );

    expect(screen.getByTestId("webhooks-section")).toHaveAttribute(
      "data-workspace-route-id",
      "ws-9",
    );
  });
});

describe("IntegrationsList Slack for deployment messages", () => {
  const LINK = { name: "Open Slack for deployment messages" };
  const show = (features) => {
    const client = new QueryClient();
    client.setQueryData(["capabilities"], { data: { features } });
    renderWithRouter(
      <QueryClientProvider client={client}>
        <IntegrationsList />
      </QueryClientProvider>,
      { route: "/dashboard/settings/integrations" },
    );
  };
  const ADMITTED = { omega_deployments: { allowed: true } };

  beforeEach(() => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "1" };
  });
  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
  });

  it("leads to its page where deployments are used", () => {
    show(ADMITTED);
    expect(screen.getByRole("link", LINK)).toHaveAttribute(
      "href",
      "/dashboard/settings/integrations/deployment-slack",
    );
  });

  it("is not there without deployments", () => {
    show({});
    expect(screen.queryByRole("link", LINK)).toBeNull();
  });

  it("is not there when agents are turned off here", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "0" };
    show(ADMITTED);
    expect(screen.queryByRole("link", LINK)).toBeNull();
  });
});
