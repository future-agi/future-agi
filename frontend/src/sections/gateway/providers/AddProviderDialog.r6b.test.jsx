import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: true,
}));
import { act, render, screen, userEvent } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AddProviderDialog from "./AddProviderDialog";

const { updateMutate, snackbars } = vi.hoisted(() => ({
  updateMutate: vi.fn(),
  snackbars: [],
}));

vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({
    mutate: updateMutate,
    isPending: false,
    isError: false,
    error: null,
  }),
  useFetchProviderModels: () => ({
    mutate: (vars, opts) =>
      vars.savedModelsOnly ? opts?.onSuccess?.({ models: ["gpt-4o"] }) : null,
    isPending: false,
  }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));

const saveEdited = async (config) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddProviderDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        provider={{ name: "openai", config }}
      />
    </QueryClientProvider>,
  );
  await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
  const [, callbacks] = updateMutate.mock.calls[0];
  await act(async () => callbacks.onSuccess?.({}));
};

beforeEach(() => {
  updateMutate.mockReset();
  snackbars.length = 0;
});

describe("Provider saved toast", () => {
  it("names a preset provider by its label, not its key", async () => {
    await saveEdited({ default_timeout: 30, models: ["gpt-4o"] });
    expect(snackbars.map((s) => s.message)).toEqual([
      'Provider "OpenAI" updated',
    ]);
  });

  it("names a provider by its saved display name", async () => {
    await saveEdited({
      display_name: "OpenAI (prod)",
      default_timeout: 30,
      models: ["gpt-4o"],
    });
    expect(snackbars.map((s) => s.message)).toEqual([
      'Provider "OpenAI (prod)" updated',
    ]);
  });
});
