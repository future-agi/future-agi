// The model helper names the button it unlocks: "Add provider" when adding,
// "Save changes" when editing an existing provider.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import { GatewayContext } from "../context/GatewayContext";
import AddProviderDialog from "./AddProviderDialog";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: false,
}));
vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useFetchProviderModels: () => ({
    isPending: false,
    mutate: (vars, opts) => {
      if (vars.savedModelsOnly) opts?.onSuccess?.({ models: [] });
    },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

function renderDialog(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <GatewayContext.Provider value={{ managedOffered: false }}>
        <AddProviderDialog
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
          existingProviders={{}}
          existingNames={[]}
          {...props}
        />
      </GatewayContext.Provider>
    </QueryClientProvider>,
  );
}

describe("Provider dialog model helper", () => {
  it("names Save changes when editing a provider with no models", () => {
    renderDialog({
      provider: {
        name: "openai",
        config: { base_url: "https://api.openai.com", models: [] },
      },
    });
    expect(
      screen.getByRole("button", { name: "Save changes" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Select at least one model to enable Save changes/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/to enable Add provider/)).toBeNull();
  });

  it("names Add provider when adding a provider", () => {
    renderDialog();
    expect(
      screen.getByText(/Select at least one model to enable Add provider/),
    ).toBeInTheDocument();
  });
});
