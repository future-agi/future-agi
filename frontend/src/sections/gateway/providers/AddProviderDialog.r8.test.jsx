// The Add provider dialog: sentence-case labels, an X that closes it, and the
// model IDs the gateway's model catalog knows for the chosen provider offered
// as options, while any typed ID is still accepted.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { GatewayContext } from "../context/GatewayContext";
import { MANAGED_CATALOG_QUERY_KEY } from "../models/hooks/useManagedModels";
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

const CATALOG = {
  models: [
    { id: "openai/gpt-4o", vendor: "openai" },
    { id: "openai/gpt-4o-mini", vendor: "openai" },
    { id: "anthropic/claude-sonnet-4", vendor: "anthropic" },
  ],
};

function renderDialog({ managedOffered = true, onClose = vi.fn() } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData([MANAGED_CATALOG_QUERY_KEY], CATALOG);
  render(
    <QueryClientProvider client={client}>
      <GatewayContext.Provider value={{ managedOffered }}>
        <AddProviderDialog
          open
          onClose={onClose}
          gatewayId="gw-1"
          existingProviders={{}}
          existingNames={[]}
        />
      </GatewayContext.Provider>
    </QueryClientProvider>,
  );
  return { onClose };
}

const openModelOptions = () => {
  const input = screen.getByLabelText("Model ID");
  fireEvent.mouseDown(input);
  fireEvent.keyDown(input, { key: "ArrowDown" });
  return input;
};

describe("Add provider dialog", () => {
  it("labels the key field in sentence case", () => {
    renderDialog();
    expect(screen.getByLabelText(/^API key/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^API Key/)).toBeNull();
  });

  it("closes from an X in the title bar", () => {
    const { onClose } = renderDialog();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("offers the catalog's model IDs for the chosen provider", () => {
    renderDialog();
    openModelOptions();
    const list = screen.getByRole("listbox");
    expect(within(list).getByText("gpt-4o")).toBeInTheDocument();
    expect(within(list).getByText("gpt-4o-mini")).toBeInTheDocument();
    expect(within(list).queryByText("claude-sonnet-4")).toBeNull();
    fireEvent.click(within(list).getByText("gpt-4o-mini"));
    expect(
      screen.getByRole("button", { name: "gpt-4o-mini" }),
    ).toBeInTheDocument();
  });

  it("still accepts a typed model ID that is not in the catalog", () => {
    renderDialog();
    const input = screen.getByLabelText("Model ID");
    fireEvent.change(input, { target: { value: "my-fine-tune" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(
      screen.getByRole("button", { name: "my-fine-tune" }),
    ).toBeInTheDocument();
  });

  it("offers no catalog options where the deployment has no model catalog", () => {
    renderDialog({ managedOffered: false });
    openModelOptions();
    expect(screen.queryByRole("listbox")).toBeNull();
  });
});
