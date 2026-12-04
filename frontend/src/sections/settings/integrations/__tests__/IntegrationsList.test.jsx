import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderWithRouter, waitFor } from "src/utils/test-utils";
import IntegrationsList from "../IntegrationsList";
import { GITHUB_INSTALL_PENDING } from "../useGitHubInstallWindow";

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

class SilentChannel {
  postMessage() {}

  close() {}
}

let closeWindow;

beforeEach(() => {
  vi.stubGlobal("BroadcastChannel", SilentChannel);
  window.localStorage.clear();
  mockCompleteInstall.mockReset();
  closeWindow = vi.spyOn(window, "close").mockImplementation(() => {});
});

afterEach(() => {
  closeWindow.mockRestore();
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("IntegrationsList GitHub return", () => {
  it("refreshes the connections while another install window is pending", async () => {
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token: "abandoned-window", at: Date.now() }),
    );
    mockCompleteInstall.mockImplementation((handoff, { onSuccess }) =>
      onSuccess({ data: { result: { outcome: "connected" } } }),
    );
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    renderWithRouter(
      <QueryClientProvider client={client}>
        <IntegrationsList />
      </QueryClientProvider>,
      {
        route:
          "/dashboard/settings/integrations?github=complete&state=s&installation_id=1",
      },
    );

    await waitFor(() => expect(mockCompleteInstall).toHaveBeenCalled());
    expect(closeWindow).toHaveBeenCalled();
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["integrations", "connections"],
    });
  });
});
