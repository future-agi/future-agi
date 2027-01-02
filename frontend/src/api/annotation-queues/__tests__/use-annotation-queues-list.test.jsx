import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import {
  annotationQueueEndpoints,
  useAnnotationQueuesList,
} from "../annotation-queues";

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
  },
}));

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  return ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

describe("useAnnotationQueuesList", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("pages through all queue pages when fetchAllPages is enabled and deduplicates rows", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: {
          count: 3,
          next: "/model-hub/annotation-queues/?limit=100&page=2",
          results: [
            { id: "q-filler-1", name: "Filler 1", status: "completed" },
            { id: "q-dup", name: "Overlap Queue", status: "active" },
          ],
        },
      })
      .mockResolvedValueOnce({
        data: {
          count: 3,
          next: null,
          results: [
            { id: "q-dup", name: "Overlap Queue", status: "active" },
            {
              id: "q-target",
              name: "Target",
              status: "active",
              viewer_role: "manager",
            },
          ],
        },
      });

    const { result } = renderHook(
      () =>
        useAnnotationQueuesList(
          { limit: 100 },
          { enabled: true, fetchAllPages: true },
        ),
      { wrapper: createWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenNthCalledWith(1, annotationQueueEndpoints.list, {
      params: { limit: 100, page: 1 },
    });
    expect(axios.get).toHaveBeenNthCalledWith(2, annotationQueueEndpoints.list, {
      params: { limit: 100, page: 2 },
    });
    expect(result.current.data.results.map((q) => q.id)).toEqual([
      "q-filler-1",
      "q-dup",
      "q-target",
    ]);
  });

  it("stops after one request when next is null", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        count: 1,
        next: null,
        results: [{ id: "q-1", name: "Only Queue", status: "active" }],
      },
    });

    const { result } = renderHook(
      () =>
        useAnnotationQueuesList(
          { limit: 100 },
          { enabled: true, fetchAllPages: true },
        ),
      { wrapper: createWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(result.current.data.results).toEqual([
      { id: "q-1", name: "Only Queue", status: "active" },
    ]);
  });

  it("keeps single-page behavior by default when fetchAllPages is false", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        count: 200,
        next: "/model-hub/annotation-queues/?limit=100&page=2",
        results: [{ id: "q-1", name: "Page One Queue", status: "active" }],
      },
    });

    const { result } = renderHook(
      () => useAnnotationQueuesList({ limit: 100 }, { enabled: true }),
      { wrapper: createWrapper() },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith(annotationQueueEndpoints.list, {
      params: { limit: 100 },
    });
  });
});
