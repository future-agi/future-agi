import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createEvent,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import AddProviderDialog from "./AddProviderDialog";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: false,
}));
const { updateMutate, savedModels } = vi.hoisted(() => ({
  updateMutate: vi.fn(),
  savedModels: { value: ["gpt-4o"] },
}));
vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({
    mutate: updateMutate,
    isPending: false,
  }),
  useFetchProviderModels: () => ({
    isPending: false,
    mutate: (vars, opts) => {
      if (vars.savedModelsOnly) {
        opts?.onSuccess?.({ models: savedModels.value });
      }
    },
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const renderDialog = (props = {}) => {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <AddProviderDialog open onClose={vi.fn()} gatewayId="gw-1" {...props} />
    </QueryClientProvider>,
  );
};

describe("AddProviderDialog saved API key display and actions", () => {
  beforeEach(() => {
    updateMutate.mockReset();
    savedModels.value = ["gpt-4o"];
  });

  it("shows a read-only masked last-4 field that blocks copy and preserves the saved key on unrelated edits", () => {
    renderDialog({
      provider: {
        name: "openai",
        config: {
          base_url: "https://api.openai.com",
          api_format: "openai",
          key_hint: {
            fragment: "sk-proj-…abcd",
            added_by_role: "Owner",
            added_at: "2026-12-20T00:00:00Z",
          },
          models: ["gpt-4o"],
        },
      },
    });

    const input = screen.getByLabelText(/^API key/);
    expect(input).toHaveValue("••••abcd");
    expect(input).toHaveAttribute("readonly");
    expect(input).toHaveAttribute("aria-readonly", "true");

    const copyEvent = createEvent.copy(input);
    fireEvent(input, copyEvent);
    expect(copyEvent.defaultPrevented).toBe(true);

    // Only Update key is offered on a required-key provider (no Delete key).
    expect(screen.getByTestId("update-provider-key-btn")).toBeVisible();
    expect(screen.queryByTestId("delete-provider-key-btn")).toBeNull();

    // Saving unrelated changes omits api_key so the saved credential stays intact.
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty("api_key");
  });

  it("opens an empty replacement password input when Update key is clicked", () => {
    renderDialog({
      provider: {
        name: "openai",
        config: {
          base_url: "https://api.openai.com",
          api_format: "openai",
          key_hint: { fragment: "…9f3a" },
          models: ["gpt-4o"],
        },
      },
    });

    expect(screen.getByLabelText(/^API key/)).toHaveValue("••••9f3a");
    fireEvent.click(screen.getByTestId("update-provider-key-btn"));

    const replacement = screen.getByLabelText(/^API key/);
    expect(replacement).toHaveAttribute("type", "password");
    expect(replacement).not.toHaveAttribute("readonly");
    expect(replacement).toHaveValue("");

    fireEvent.change(replacement, { target: { value: "sk-new-secret-key" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config.api_key).toBe(
      "sk-new-secret-key",
    );
  });

  it("confirms Delete key via ConfirmDialog on keyless-capable endpoints and clears api_key on save", () => {
    savedModels.value = ["strands-decider"];
    renderDialog({
      provider: {
        name: "custom-systemone",
        config: {
          base_url: "https://decider.example.com",
          api_format: "systemone",
          key_hint: { fragment: "…wxyz" },
          models: ["strands-decider"],
        },
      },
    });

    expect(screen.getByLabelText(/^API key/)).toHaveValue("••••wxyz");
    fireEvent.click(screen.getByTestId("delete-provider-key-btn"));

    const confirmHeading = screen.getByText("Delete saved API key?");
    const confirmDialog = confirmHeading.closest('[role="dialog"]');
    expect(confirmDialog).not.toBeNull();

    // Cancel keeps the read-only masked key intact.
    fireEvent.click(within(confirmDialog).getByRole("button", { name: "Cancel" }));
    expect(screen.getByLabelText(/^API key/)).toHaveValue("••••wxyz");

    // Confirm marks the key for deletion and sends api_key: "" on Save.
    fireEvent.click(screen.getByTestId("delete-provider-key-btn"));
    const confirmDialogAgain = screen
      .getByText("Delete saved API key?")
      .closest('[role="dialog"]');
    fireEvent.click(
      within(confirmDialogAgain).getByRole("button", { name: "Delete key" }),
    );
    expect(
      screen.getByText("Saved API key will be removed when you save changes."),
    ).toBeVisible();

    fireEvent.click(
      screen.getByRole("button", { name: "Save changes", hidden: true }),
    );
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config.api_key).toBe("");
  });

  it("keeps the editable empty API key field for new providers", () => {
    renderDialog();
    const input = screen.getByLabelText(/^API key/);
    expect(input).toHaveAttribute("type", "password");
    expect(input).not.toHaveAttribute("readonly");
    expect(input).toHaveValue("");
    expect(screen.queryByTestId("update-provider-key-btn")).toBeNull();
    expect(screen.queryByTestId("delete-provider-key-btn")).toBeNull();
  });
});
