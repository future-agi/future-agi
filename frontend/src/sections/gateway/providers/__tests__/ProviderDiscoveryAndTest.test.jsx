import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import AddProviderDialog from "../AddProviderDialog";
import { PROVIDER_MODEL_DISCOVERY_ENABLED } from "../providerDiscovery";

const { discover, hydrate, save } = vi.hoisted(() => ({
  discover: vi.fn(),
  hydrate: vi.fn(),
  save: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useGatewayConfig: () => ({ data: {} }),
  useProviderHealth: () => ({ data: { providers: [] } }),
  useReloadConfig: () => ({ mutate: vi.fn() }),
  useUpdateProvider: () => ({ mutate: save, isPending: false }),
  useFetchProviderModels: () => ({
    isPending: false,
    mutate: (vars, callbacks) => {
      if (vars.savedModelsOnly) return hydrate(vars, callbacks);
      return discover(vars, callbacks);
    },
  }),
}));

describe("BYOK provider model discovery and refresh", () => {
  beforeEach(() => {
    discover.mockReset();
    hydrate.mockReset();
    save.mockReset();
  });

  it("enables provider model discovery by default", () => {
    expect(PROVIDER_MODEL_DISCOVERY_ENABLED).toBe(true);
  });

  it("exposes Refresh models in edit mode and merges newly discovered models without dropping saved ones", async () => {
    hydrate.mockImplementation((_vars, callbacks) => {
      callbacks?.onSuccess?.({ models: ["gpt-4o"] });
    });
    discover.mockImplementation((_vars, callbacks) => {
      callbacks?.onSuccess?.({ models: ["gpt-4o", "gpt-5-mini"] });
    });

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <AddProviderDialog
          open
          onClose={vi.fn()}
          provider={{
            name: "openai",
            config: {
              api_format: "openai",
              base_url: "https://api.openai.com/v1",
              models: ["gpt-4o"],
            },
          }}
        />
      </QueryClientProvider>,
    );

    const refreshBtn = await screen.findByTestId("refresh-provider-models-btn");
    expect(refreshBtn).toBeEnabled();
    const callsBefore = discover.mock.calls.length;
    await userEvent.click(refreshBtn);
    await waitFor(() => {
      expect(discover.mock.calls.length).toBeGreaterThan(callsBefore);
    });
    expect(screen.getByText(/2 available/)).toBeInTheDocument();
  });
});
