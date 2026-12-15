import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import AddProviderDialog from "./AddProviderDialog";

const { updateMutate } = vi.hoisted(() => ({ updateMutate: vi.fn() }));
vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: updateMutate, isPending: false }),
  useFetchProviderModels: () => ({
    isPending: false,
    mutate: (vars, opts) => opts?.onError?.(new Error("down")),
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const renderAdd = (props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddProviderDialog open onClose={vi.fn()} gatewayId="gw-1" {...props} />
    </QueryClientProvider>,
  );

beforeEach(() => updateMutate.mockReset());

describe("Add provider opens an empty add flow (G24d)", () => {
  it("does not preselect a connected provider when providers exist", () => {
    renderAdd({
      existingProviders: {
        openai: { base_url: "https://api.openai.com" },
        anthropic: { base_url: "https://api.anthropic.com" },
      },
      existingNames: ["openai", "anthropic"],
    });
    expect(
      screen.getByText("Add provider", { selector: "h2" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Edit existing provider")).toBeNull();
    expect(screen.queryByText(/Already connected/)).toBeNull();
    expect(screen.queryByText(/Saved models could not be loaded/)).toBeNull();
    expect(screen.queryByRole("button", { name: /save changes/i })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Add provider" }),
    ).toBeInTheDocument();
  });

  it("labels the edit save in sentence case", () => {
    renderAdd({
      provider: { name: "openai", config: { base_url: "https://x.test" } },
    });
    expect(
      screen.getByRole("button", { name: "Save changes" }),
    ).toBeInTheDocument();
  });
});
