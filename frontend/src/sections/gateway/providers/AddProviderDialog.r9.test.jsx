// The Add and Edit provider dialogs: sentence-case labels in Advanced, the
// connection summary naming the API format by its display name, a helper that
// names the button it unlocks, an inline message when a required field is left
// empty, and the provider's display name in the locked Provider name field.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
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
      if (vars.savedModelsOnly) opts?.onSuccess?.({ models: ["saved-model"] });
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

const openAdvanced = () =>
  fireEvent.click(
    screen.getByRole("button", { name: "Advanced connection settings" }),
  );

describe("Add provider dialog, Advanced connection settings", () => {
  it("labels the Advanced fields in sentence case", () => {
    renderDialog();
    openAdvanced();
    expect(screen.getByLabelText("API format")).toBeInTheDocument();
    expect(screen.getByLabelText("Max concurrent")).toBeInTheDocument();
    expect(screen.getByLabelText("API path prefix")).toBeInTheDocument();
    expect(screen.queryByLabelText("API Format")).toBeNull();
    expect(screen.queryByLabelText("Max Concurrent")).toBeNull();
    expect(screen.queryByLabelText("API Path Prefix")).toBeNull();
  });

  it("names the API format by its display name in the summary", () => {
    renderDialog();
    expect(screen.getByText(/API format: OpenAI/)).toBeInTheDocument();
    expect(screen.queryByText(/API format: openai/)).toBeNull();
  });

  it("names the Add provider button in the model helper", () => {
    renderDialog();
    expect(
      screen.getByText(/Select at least one model to enable Add provider/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/to enable Save\b/)).toBeNull();
  });
});

describe("Add provider dialog, required fields and Add model", () => {
  it("shows an inline message under an API key left empty on blur", () => {
    renderDialog();
    const key = screen.getByLabelText(/^API key/);
    fireEvent.focus(key);
    fireEvent.change(key, { target: { value: "sk-x" } });
    fireEvent.change(key, { target: { value: "" } });
    fireEvent.blur(key);
    expect(key).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Enter an API key to continue")).toBeVisible();
    // Blur is a hint, not a failed save: no error summary at the top.
    expect(screen.queryByText(/before saving/)).toBeNull();
  });

  it("clears the blur message once a key is typed", () => {
    renderDialog();
    const key = screen.getByLabelText(/^API key/);
    fireEvent.blur(key);
    expect(screen.getByText("Enter an API key to continue")).toBeVisible();
    fireEvent.change(key, { target: { value: "sk-x" } });
    expect(screen.queryByText("Enter an API key to continue")).toBeNull();
    expect(key).toHaveAttribute("aria-invalid", "false");
  });

  it("keeps Add model outlined once an ID is typed (Add provider stays the one primary)", () => {
    renderDialog();
    const addModel = screen.getByRole("button", { name: "Add model" });
    expect(addModel).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Model ID"), {
      target: { value: "gpt-4o" },
    });
    expect(addModel).toBeEnabled();
    expect(addModel.className).toMatch(/MuiButton-outlined/);
  });
});

describe("Edit provider dialog", () => {
  it("shows the provider's display name, not its raw id, in Provider name", () => {
    renderDialog({
      provider: {
        name: "anthropic",
        config: {
          base_url: "https://api.anthropic.com",
          api_format: "anthropic",
          models: ["saved-model"],
        },
      },
    });
    const field = screen.getByLabelText(/^Provider name/);
    expect(field).toHaveValue("Anthropic");
    expect(field).toBeDisabled();
  });

  it("labels the Advanced fields in sentence case", () => {
    renderDialog({
      provider: {
        name: "anthropic",
        config: {
          base_url: "https://api.anthropic.com",
          api_format: "anthropic",
          models: ["saved-model"],
        },
      },
    });
    openAdvanced();
    expect(screen.getByLabelText("API format")).toBeInTheDocument();
    expect(screen.getByLabelText("Max concurrent")).toBeInTheDocument();
    expect(screen.getByText(/API format: Anthropic/)).toBeInTheDocument();
  });
});
