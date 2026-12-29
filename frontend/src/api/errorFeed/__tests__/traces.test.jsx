import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { useErrorFeedTraces } from "../error-feed";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    errorFeed: { traces: (id) => `/tracer/feed/issues/${id}/traces/` },
  },
}));

const page = (id) => ({
  data: { status: true, result: { traces: [{ id }], total: 230 } },
});

function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { wrapper };
}

beforeEach(() => vi.clearAllMocks());

describe("useErrorFeedTraces", () => {
  it("keeps the previous page as placeholder until the next one arrives", async () => {
    let resolveNext;
    axios.get.mockImplementation((_path, { params }) =>
      params.offset === 0
        ? Promise.resolve(page("trace-1"))
        : new Promise((resolve) => {
            resolveNext = resolve;
          }),
    );
    const { wrapper } = setup();
    const { result, rerender } = renderHook(
      (params) => useErrorFeedTraces("E-1", params),
      { wrapper, initialProps: { limit: 50, offset: 0 } },
    );
    await waitFor(() =>
      expect(result.current.data?.traces[0].id).toBe("trace-1"),
    );
    expect(result.current.isPlaceholderData).toBe(false);

    rerender({ limit: 50, offset: 50 });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(axios.get).toHaveBeenLastCalledWith(
      "/tracer/feed/issues/E-1/traces/",
      { params: { limit: 50, offset: 50 } },
    );
    expect(result.current.isPlaceholderData).toBe(true);
    expect(result.current.data.traces[0].id).toBe("trace-1");

    await act(async () => resolveNext(page("trace-51")));
    await waitFor(() =>
      expect(result.current.data.traces[0].id).toBe("trace-51"),
    );
    expect(result.current.isPlaceholderData).toBe(false);
  });
});
