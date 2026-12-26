import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import {
  AUTH_REPLAY_MASK_CLASS,
  maskReplayInput,
} from "src/utils/sessionReplayPolicy";
import AddProviderDialog from "./AddProviderDialog";

vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => false,
  useUpdateProvider: () => ({ mutate: vi.fn(), isPending: false }),
  useFetchProviderModels: () => ({
    isPending: false,
    mutate: vi.fn(),
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("AddProviderDialog AWS Access Key ID replay masking", () => {
  it("marks the AWS Access Key ID field with AUTH_REPLAY_MASK_CLASS so replay masks it", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AddProviderDialog
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
          provider={{ name: "bedrock", config: { aws_region: "us-east-1" } }}
        />
      </QueryClientProvider>,
    );

    const accessKeyInput = screen.getByLabelText(/AWS Access Key ID/i);
    expect(accessKeyInput.getAttribute("autocomplete")).toBe("off");
    expect(accessKeyInput.closest(`.${AUTH_REPLAY_MASK_CLASS}`)).not.toBeNull();
    expect(maskReplayInput("AKIAEXAMPLE123456", accessKeyInput)).toBe(
      "*".repeat("AKIAEXAMPLE123456".length),
    );
  });
});
