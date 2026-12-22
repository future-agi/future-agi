import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, act } from "@testing-library/react";
import axios, { endpoints } from "src/utils/axios";
import { useRotateApiKey } from "../hooks/useApiKeys";

vi.mock("src/utils/axios", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    default: {
      post: vi.fn(),
    },
  };
});

function createWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

const SOURCE_KEY = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "prod-key",
  owner: "alice@example.com",
  status: "active",
  allowedModels: ["gpt-4o"],
  allowedProviders: ["openai"],
  metadata: { env: "prod", org_id: "org-1" },
};

describe("useRotateApiKey server rotation contract", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("posts rotates_key_id and revoke_rotated_key and confirms rotation payload", async () => {
    axios.post.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          id: "22222222-2222-2222-2222-222222222222",
          name: "prod-key",
          status: "active",
          key: "sk-agentcc-rotated-secret",
          rotation: {
            rotated_key_id: SOURCE_KEY.id,
            status: "revoked",
            expiry_copied: true,
            gateway_revocation_confirmed: true,
          },
        },
      },
    });

    const { result } = renderHook(() => useRotateApiKey(), {
      wrapper: createWrapper(),
    });

    let outcome;
    await act(async () => {
      outcome = await result.current.mutateAsync(SOURCE_KEY);
    });

    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(endpoints.gateway.createApiKey, {
      name: "prod-key",
      owner: "alice@example.com",
      allowed_models: ["gpt-4o"],
      allowed_providers: ["openai"],
      metadata: { env: "prod" },
      rotates_key_id: SOURCE_KEY.id,
      revoke_rotated_key: true,
    });
    expect(outcome.secret).toBe("sk-agentcc-rotated-secret");
    expect(outcome.oldRevoked).toBe(true);
    expect(outcome.gatewayRevoked).toBe(true);
    expect(outcome.expiryCopied).toBe(true);
    expect(outcome.revokeWarning).toBeNull();
  });

  it("propagates server refusal without issuing any follow-up call", async () => {
    axios.post.mockRejectedValueOnce(new Error("Cannot rotate a revoked API key."));

    const { result } = renderHook(() => useRotateApiKey(), {
      wrapper: createWrapper(),
    });

    await expect(
      act(async () => {
        await result.current.mutateAsync(SOURCE_KEY);
      }),
    ).rejects.toThrow("Cannot rotate a revoked API key.");

    expect(axios.post).toHaveBeenCalledTimes(1);
  });
});
