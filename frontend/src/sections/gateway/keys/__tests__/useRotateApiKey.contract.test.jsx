import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { renderHook, act } from "@testing-library/react";
import { enqueueSnackbar } from "notistack";
import { endpoints } from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { useRotateApiKey } from "../hooks/useApiKeys";

const postMock = vi.hoisted(() => vi.fn());

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    default: {
      post: postMock,
    },
  };
});

function createWrapper() {
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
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
    postMock.mockClear();
  });

  it("posts rotates_key_id and revoke_rotated_key and confirms rotation payload", async () => {
    postMock.mockResolvedValueOnce({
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

    expect(postMock).toHaveBeenCalledTimes(1);
    expect(postMock).toHaveBeenCalledWith(endpoints.gateway.createApiKey, {
      name: "prod-key",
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
    const refusal = new Error("Cannot rotate a revoked API key.");
    postMock.mockImplementationOnce(() => Promise.reject(refusal));

    const { result } = renderHook(() => useRotateApiKey(), {
      wrapper: createWrapper(),
    });

    let caught;
    await act(async () => {
      try {
        await result.current.mutateAsync(SOURCE_KEY);
      } catch (err) {
        caught = err;
      }
    });

    expect(caught).toBe(refusal);
    expect(postMock).toHaveBeenCalledTimes(1);
    // The page shows the reason; the app does not repeat it.
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
