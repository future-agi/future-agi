import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import AddProviderDialog from "./AddProviderDialog";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: true,
}));

const { updateMutate, fetchMutate, fetchState } = vi.hoisted(() => ({
  updateMutate: vi.fn(),
  fetchMutate: vi.fn(),
  fetchState: { isPending: false },
}));

vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: updateMutate, isPending: false }),
  useFetchProviderModels: () => ({
    get isPending() {
      return fetchState.isPending;
    },
    mutate: (vars, opts) => {
      if (vars.savedModelsOnly) {
        opts?.onSuccess?.({ models: ["gpt-4o"], dropped_model_count: 0 });
        return;
      }
      fetchMutate(vars, opts);
    },
  }),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const renderDialog = (props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddProviderDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        initialPreset="openai"
        {...props}
      />
    </QueryClientProvider>,
  );

beforeEach(() => {
  updateMutate.mockReset();
  fetchMutate.mockReset();
  fetchState.isPending = false;
});

describe("AddProviderDialog manual models while lookup is in flight (#7134)", () => {
  it("keeps Save disabled while lookup is pending with no manual models, then enables Save once a model is entered by hand", async () => {
    fetchState.isPending = true;
    renderDialog();

    fireEvent.change(screen.getByLabelText(/^API key/), {
      target: { value: "fixture-pending-key" },
    });

    // While lookup is in flight and no manual models are entered, Save is disabled.
    const loadingButton = screen.getByRole("button", {
      name: "Loading models...",
    });
    expect(loadingButton).toBeDisabled();

    // Entering a model by hand lifts the Save block even while fetchModels.isPending is true.
    await userEvent.type(
      screen.getByLabelText("Model ID"),
      "custom-manual-model{enter}",
    );

    const addButton = await screen.findByRole("button", {
      name: "Add provider",
    });
    await waitFor(() => expect(addButton).toBeEnabled());

    fireEvent.click(addButton);
    expect(updateMutate).toHaveBeenCalledOnce();
    const { config } = updateMutate.mock.calls[0][0];
    expect(config.api_key).toBe("fixture-pending-key");
    expect(config.models).toEqual(["custom-manual-model"]);
  });

  it("reports a lookup timeout error clearly while still letting hand-entered models save", async () => {
    fetchMutate.mockImplementation((_vars, opts) => {
      opts?.onError?.(
        new Error(
          "Model lookup timed out. Check the provider's base URL and try again, or enter model IDs manually.",
        ),
      );
    });

    renderDialog();

    fireEvent.change(screen.getByLabelText(/^API key/), {
      target: { value: "fixture-timeout-key" },
    });

    expect(
      await screen.findByText(
        /Model lookup timed out\. Check the provider's base URL/i,
        {},
        { timeout: 4000 },
      ),
    ).toBeInTheDocument();

    await userEvent.type(
      screen.getByLabelText("Model ID"),
      "fallback-model{enter}",
    );

    const addButton = screen.getByRole("button", { name: "Add provider" });
    await waitFor(() => expect(addButton).toBeEnabled());
    fireEvent.click(addButton);

    expect(updateMutate).toHaveBeenCalledOnce();
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "fallback-model",
    ]);
  });
});
