import { describe, expect, it, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PropTypes from "prop-types";
import axios from "src/utils/axios";
import {
  environmentVersionsKey,
  lockPreviewKey,
  useLockVersion,
} from "../versions";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn(),
    },
  };
});

function makeWrapper(queryClient) {
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("useLockVersion cache ordering and error reconciliation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("cancels exact versions queries before writing the lock response", async () => {
    const queryClient = new QueryClient();
    const order = [];
    const origCancel = queryClient.cancelQueries.bind(queryClient);
    const origSet = queryClient.setQueryData.bind(queryClient);
    vi.spyOn(queryClient, "cancelQueries").mockImplementation(async (opts) => {
      order.push(["cancel", opts]);
      return origCancel(opts);
    });
    vi.spyOn(queryClient, "setQueryData").mockImplementation((key, data) => {
      order.push(["set", key]);
      return origSet(key, data);
    });

    const payload = {
      environment: [],
      suite: [],
      agent: [],
      locked_versions: [],
    };
    axios.post.mockResolvedValueOnce({ data: payload });

    const { result } = renderHook(() => useLockVersion("env-1"), {
      wrapper: makeWrapper(queryClient),
    });

    await act(async () => {
      await result.current.mutateAsync({
        environmentVersionId: "ev-1",
        suiteVersionId: "sv-1",
      });
    });

    expect(order[0]).toEqual([
      "cancel",
      { queryKey: environmentVersionsKey("env-1"), exact: true },
    ]);
    expect(order[1]).toEqual(["set", environmentVersionsKey("env-1")]);
  });

  it("refetches versions and preview on a 5xx or network error", async () => {
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    axios.post.mockRejectedValueOnce({
      response: { status: 503 },
      message: "unavailable",
    });

    const { result } = renderHook(() => useLockVersion("env-2"), {
      wrapper: makeWrapper(queryClient),
    });

    await act(async () => {
      await expect(
        result.current.mutateAsync({
          environmentVersionId: "ev-1",
          suiteVersionId: "sv-1",
        }),
      ).rejects.toBeDefined();
    });

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: environmentVersionsKey("env-2"),
      exact: true,
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: lockPreviewKey("env-2"),
      exact: true,
    });
  });

  it("refreshes Overview followers on version_conflict and uses exact invalidation on 422", async () => {
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    axios.post.mockRejectedValueOnce({
      response: { status: 409, data: { error: "version_conflict" } },
    });

    const { result } = renderHook(() => useLockVersion("env-3"), {
      wrapper: makeWrapper(queryClient),
    });

    await act(async () => {
      await expect(
        result.current.mutateAsync({
          environmentVersionId: "ev-1",
          suiteVersionId: "sv-1",
        }),
      ).rejects.toBeDefined();
    });

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["harness-environment", "env-3"],
    });

    invalidate.mockClear();
    axios.post.mockRejectedValueOnce({
      response: { status: 422, data: { error: "lock_too_few_test" } },
    });

    await act(async () => {
      await expect(
        result.current.mutateAsync({
          environmentVersionId: "ev-1",
          suiteVersionId: "sv-1",
        }),
      ).rejects.toBeDefined();
    });

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: environmentVersionsKey("env-3"),
      exact: true,
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: lockPreviewKey("env-3"),
      exact: true,
    });
  });
});
