import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "src/utils/test-utils";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, waitFor } from "@testing-library/react";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import { useUpdateApiKey } from "./useApiKeys";

const { patch } = vi.hoisted(() => ({ patch: vi.fn() }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { patch },
  endpoints: { gateway: { updateApiKey: (id) => `/keys/${id}/update` } },
}));

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(() => {
  patch.mockReset();
  enqueueSnackbar.mockReset();
  // The app's own cache handler, as app.jsx wires it.
  client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });
});

describe("useUpdateApiKey (r6b)", () => {
  it.each([
    ["a refusal", { statusCode: 400, result: "This key has a fixed expiry." }],
    [
      "a gateway sign-in refusal",
      { statusCode: 401, result: "Gateway authentication failed" },
    ],
  ])(
    "leaves %s to the Edit dialog's inline alert, with no app-wide toast",
    async (_name, error) => {
      patch.mockRejectedValue(error);
      const { result } = renderHook(() => useUpdateApiKey(), { wrapper });
      act(() => result.current.mutate({ keyId: "key-a", name: "CI key" }));
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    },
  );
});
