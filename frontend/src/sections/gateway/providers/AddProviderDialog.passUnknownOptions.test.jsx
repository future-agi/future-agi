import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import AddProviderDialog from "./AddProviderDialog";
import ProviderDetailDrawer from "./ProviderDetailDrawer";
import { buildProviderRows } from "./provider-rows";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: false,
}));
const { updateMutate } = vi.hoisted(() => ({ updateMutate: vi.fn() }));
vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: updateMutate, isPending: false }),
  useFetchProviderModels: () => ({
    isPending: false,
    mutate: (vars, opts) => {
      if (vars.savedModelsOnly) opts?.onSuccess?.({ models: ["saved-model"] });
    },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const NAME = "Send all picture and sound options";
const renderDialog = (config) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddProviderDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        {...(config && {
          provider: {
            name: "own-proxy",
            config: { has_api_key: true, models: ["saved-model"], ...config },
          },
        })}
      />
    </QueryClientProvider>,
  );
const advanced = () =>
  fireEvent.click(
    screen.getByRole("button", { name: "Advanced connection settings" }),
  );
const save = (name) => {
  fireEvent.click(screen.getByRole("button", { name }));
  expect(updateMutate).toHaveBeenCalledOnce();
  return updateMutate.mock.calls[0][0].config;
};
const own = { base_url: "https://proxy.example.com", api_format: "openai" };

beforeEach(() => updateMutate.mockReset());

describe("the switch that sends every picture and sound option", () => {
  it("is off for a new provider and is sent when it is turned on", () => {
    renderDialog();
    advanced();
    const input = screen.getByRole("checkbox", { name: NAME });
    expect(input).not.toBeChecked();
    expect(input).toHaveAccessibleDescription(/LiteLLM/);
    fireEvent.click(input);
    expect(
      screen.getByText(/Custom settings.*All picture and sound options/),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^API key/), {
      target: { value: "fixture-key" },
    });
    fireEvent.change(screen.getByPlaceholderText(/model IDs/i), {
      target: { value: "manual-model" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add model" }));
    expect(save("Add provider").pass_unknown_options).toBe(true);
  });

  it.each([
    ["pass_unknown_options", { pass_unknown_options: true }],
    ["passUnknownOptions", { passUnknownOptions: true }],
  ])("stays on when something else is saved (%s)", (_, saved) => {
    renderDialog({ ...own, ...saved });
    advanced();
    expect(screen.getByRole("checkbox", { name: NAME })).toBeChecked();
    fireEvent.change(screen.getByLabelText("Max concurrent"), {
      target: { value: "7" },
    });
    expect(save("Save changes")).toMatchObject({
      max_concurrent: 7,
      pass_unknown_options: true,
    });
  });

  it("is left out of a save when it is off, which turns it off", () => {
    renderDialog({ ...own, pass_unknown_options: true });
    advanced();
    fireEvent.click(screen.getByRole("checkbox", { name: NAME }));
    expect(save("Save changes")).not.toHaveProperty("pass_unknown_options");
  });

  it("is not in a provider that was saved before", () => {
    renderDialog(own);
    advanced();
    expect(screen.getByRole("checkbox", { name: NAME })).not.toBeChecked();
    expect(
      screen.getByText(/^Custom settings|^Default settings/),
    ).not.toHaveTextContent("All picture and sound options");
    expect(save("Save changes")).not.toHaveProperty("pass_unknown_options");
  });

  it("is only there for the formats that have such options", async () => {
    renderDialog({ ...own, pass_unknown_options: true });
    advanced();
    await userEvent.click(screen.getByLabelText("API format"));
    await userEvent.click(screen.getByRole("option", { name: /Anthropic/ }));
    expect(screen.queryByRole("checkbox", { name: NAME })).toBeNull();
    fireEvent.change(screen.getByLabelText(/^API key/), {
      target: { value: "fixture-key" },
    });
    expect(save("Save changes")).not.toHaveProperty("pass_unknown_options");
  });
});

describe("the provider's details", () => {
  it.each([
    [{ pass_unknown_options: true }, true],
    [{ pass_unknown_options: false }, false],
    [{}, false],
  ])("say that all are sent only when they are (%j)", (saved, shown) => {
    const [row] = buildProviderRows({
      providers: { "own-proxy": { ...own, ...saved } },
    });
    render(
      <ProviderDetailDrawer row={row} onClose={vi.fn()} orgProviders={[]} />,
    );
    expect(Boolean(screen.queryByText("All are sent"))).toBe(shown);
  });
});
