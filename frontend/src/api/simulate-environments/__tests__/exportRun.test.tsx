import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { useExportRunResults } from "../exportRun";

const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<typeof import("notistack")>()),
  enqueueSnackbar,
}));

const exportRun = () => {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useExportRunResults("run-1"), {
    wrapper,
  });
  act(() => result.current.mutate({ query: null, format: "csv" }));
};

const toasted = (message: string) =>
  waitFor(() =>
    expect(enqueueSnackbar).toHaveBeenCalledWith(message, { variant: "error" }),
  );

describe("useExportRunResults", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    enqueueSnackbar.mockReset();
  });

  // The real interceptor runs: only the transport is replaced.
  const answer = (status: number, body: string) => {
    axios.defaults.adapter = (config) =>
      Promise.reject(
        Object.assign(new Error(`Request failed with status code ${status}`), {
          config,
          response: { status, config, headers: {}, data: new Blob([body]) },
        }),
      );
  };

  it("says why the server refused an export it could not make", async () => {
    answer(500, JSON.stringify({ message: "The export store is full." }));

    exportRun();

    await toasted("The export store is full.");
  });

  it("falls back to its own text for a body it cannot read", async () => {
    answer(502, "<html>Bad gateway</html>");

    exportRun();

    await toasted("Run export could not be generated");
  });
});
