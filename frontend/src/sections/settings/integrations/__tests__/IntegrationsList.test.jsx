import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderWithRouter, screen, waitFor } from "src/utils/test-utils";
import IntegrationsList from "../IntegrationsList";
import {
  GITHUB_INSTALL_MESSAGE,
  GITHUB_INSTALL_PENDING,
  GITHUB_INSTALL_WINDOW,
} from "../useGitHubInstallWindow";

const mockCompleteInstall = vi.fn();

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
  useStartGitHubInstall: () => ({ mutate: vi.fn(), isPending: false }),
  useStartSlackInstall: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("../AddIntegrationWizard", () => ({ default: () => null }));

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
    expect(posted).toEqual([
      { type: GITHUB_INSTALL_MESSAGE, outcome: "connected" },
    ]);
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
    expect(posted).toEqual([
      {
        type: GITHUB_INSTALL_MESSAGE,
        token: "popup-window",
        outcome: "connected",
      },
    ]);
  });
});
