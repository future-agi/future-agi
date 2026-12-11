import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

import AddProviderDialog from "../AddProviderDialog";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: { result: {} } }),
    post: vi.fn().mockResolvedValue({ data: { result: {} } }),
  },
  endpoints: {
    gateway: {
      providerTest: "/agentcc/provider-credentials/test/",
    },
  },
}));

vi.mock("../hooks/useManagedCatalog", () => ({
  useManagedCatalog: () => ({ data: null, isLoading: false }),
}));

vi.mock("../hooks/useProviderCredentials", () => ({
  useCreateProviderCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useUpdateProviderCredential: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("../hooks/useGatewayConfig", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useGatewayConfig: () => ({ data: null }),
    useUpdateGatewayConfig: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useUpdateProvider: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useFetchProviderModels: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});

beforeEach(() => {
  vi.clearAllMocks();
});

describe("AddProviderDialog — comma-separated model IDs + Enter (Finding #6)", () => {
  it("splits comma-separated model IDs into separate chips when committed with Enter", async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <AddProviderDialog
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
          initialPreset="custom"
          existingProviders={{}}
        />
      </QueryClientProvider>,
    );

    const modelInput = screen.getByLabelText("Model ID");
    fireEvent.change(modelInput, {
      target: { value: "google/gemini-4-neon, openai/gpt-6.2-sol" },
    });
    fireEvent.keyDown(modelInput, { key: "Enter", code: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("google/gemini-4-neon")).toBeInTheDocument();
      expect(screen.getByText("openai/gpt-6.2-sol")).toBeInTheDocument();
    });
    expect(
      screen.queryByText("google/gemini-4-neon, openai/gpt-6.2-sol"),
    ).toBeNull();
  });
});
