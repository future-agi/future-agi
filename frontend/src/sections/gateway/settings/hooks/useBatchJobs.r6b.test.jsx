import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { waitFor } from "@testing-library/react";
import { useSubmitBatch } from "./useBatchJobs";

const { get, post, mockEnqueueSnackbar } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  mockEnqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get, post },
  endpoints: {
    gateway: {
      batch: {
        submit: (id) => `/agentcc/gateways/${id}/submit-batch/`,
        get: (id) => `/agentcc/gateways/${id}/get-batch/`,
        cancel: (id) => `/agentcc/gateways/${id}/cancel-batch/`,
      },
    },
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

const wrapper = ({ children }) => {
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: () => {} }),
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
};

// A raw batch id is never shown as content: the new job's row carries it
// behind Copy reference, so the success message does not repeat it.
describe("submitting a batch job", () => {
  beforeEach(() => {
    post.mockReset();
    mockEnqueueSnackbar.mockClear();
  });

  it("confirms the submission without showing the job's id", async () => {
    post.mockResolvedValue({
      data: {
        status: true,
        result: { batch_id: "batch_abc123", status: "processing" },
      },
    });
    const { result } = renderHook(() => useSubmitBatch(), { wrapper });
    await result.current.mutateAsync({
      gatewayId: "default",
      requests: [{ model: "m" }],
    });
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith("Batch job submitted", {
        variant: "success",
      }),
    );
    for (const [message] of mockEnqueueSnackbar.mock.calls) {
      expect(message).not.toContain("batch_abc123");
    }
  });
});
