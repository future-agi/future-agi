import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useBoardOptions } from "../useLeaderboards";

const h = vi.hoisted(() => ({ fetch: vi.fn() }));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchDatasetRuns: h.fetch,
}));

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
afterEach(() => client.clear());

describe("board options read", () => {
  it("retries a failed dataset metrics read on request", async () => {
    h.fetch
      .mockRejectedValueOnce({ statusCode: 500, result: "Server unavailable" })
      .mockResolvedValueOnce({
        data: {
          result: {
            results: [],
            metric_defs: [{ key: "eval:quality", name: "Quality" }],
          },
        },
      });
    const wrapper = ({ children }) =>
      createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(() => useBoardOptions(["dataset"]), {
      wrapper,
    });
    await waitFor(() => expect(result.current.error).toBeTruthy());
    expect(h.fetch).toHaveBeenCalledTimes(1);
    act(() => result.current.retry());
    await waitFor(() => expect(result.current.error).toBeFalsy());
    expect(h.fetch).toHaveBeenCalledTimes(2);
    expect(result.current.columns.map((c) => c.key)).toContain("eval:quality");
  });
});
