import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import AddProviderDialog from "./AddProviderDialog";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: false,
}));
vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useFetchProviderModels: () => ({ isPending: false, mutate: vi.fn() }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("Add provider dialog (r5)", () => {
  it("opens an Add as an add, not an edit of the provider that loaded after mount", () => {
    const client = new QueryClient();
    const ui = (props) => (
      <QueryClientProvider client={client}>
        <AddProviderDialog onClose={vi.fn()} gatewayId="gw-1" {...props} />
      </QueryClientProvider>
    );
    const view = render(ui({ open: false, existingProviders: {} }));
    view.rerender(
      ui({
        open: false,
        existingProviders: { openai: { base_url: "https://api.openai.com" } },
        existingNames: ["openai"],
      }),
    );
    view.rerender(
      ui({
        open: true,
        existingProviders: { openai: { base_url: "https://api.openai.com" } },
        existingNames: ["openai"],
      }),
    );
    expect(screen.queryByText("Edit existing provider")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
  });
});
