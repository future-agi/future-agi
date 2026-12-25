import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  patch: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      patch: mocks.patch,
      post: mocks.post,
      delete: mocks.delete,
    },
  };
});

vi.mock("notistack", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));

const {
  useSaveErrorFeedAlert,
  useDeleteErrorFeedAlert,
  useTestErrorFeedAlert,
} = await import("../alerts");

function wrapper({ children }) {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe("errorFeed alerts mutation error toasts", () => {
  beforeEach(() => {
    mocks.patch.mockReset();
    mocks.post.mockReset();
    mocks.delete.mockReset();
    mocks.enqueueSnackbar.mockReset();
  });

  it("shows the server 403 message for save, delete, and test mutations", async () => {
    const err403 = {
      message: "Workspace write access is required.",
      statusCode: 403,
    };
    mocks.patch.mockRejectedValueOnce(err403);
    mocks.delete.mockRejectedValueOnce(err403);
    mocks.post.mockRejectedValueOnce(err403);

    const save = renderHook(() => useSaveErrorFeedAlert(), { wrapper });
    await act(async () => {
      await save.result.current
        .mutateAsync({ id: "r-1", enabled: false })
        .catch(() => {});
    });
    expect(mocks.enqueueSnackbar).toHaveBeenLastCalledWith(
      "Workspace write access is required.",
      { variant: "error" },
    );

    const del = renderHook(() => useDeleteErrorFeedAlert(), { wrapper });
    await act(async () => {
      await del.result.current.mutateAsync("r-1").catch(() => {});
    });
    expect(mocks.enqueueSnackbar).toHaveBeenLastCalledWith(
      "Workspace write access is required.",
      { variant: "error" },
    );

    const testMut = renderHook(() => useTestErrorFeedAlert(), { wrapper });
    await act(async () => {
      await testMut.result.current.mutateAsync("r-1").catch(() => {});
    });
    expect(mocks.enqueueSnackbar).toHaveBeenLastCalledWith(
      "Workspace write access is required.",
      { variant: "error" },
    );
  });

  it("falls back to generic copy when the error has no message", async () => {
    mocks.patch.mockRejectedValueOnce({});
    mocks.delete.mockRejectedValueOnce({});
    mocks.post.mockRejectedValueOnce({});

    const save = renderHook(() => useSaveErrorFeedAlert(), { wrapper });
    await act(async () => {
      await save.result.current
        .mutateAsync({ id: "r-1", enabled: false })
        .catch(() => {});
    });
    expect(mocks.enqueueSnackbar).toHaveBeenLastCalledWith(
      "Could not save the alert rule.",
      { variant: "error" },
    );

    const del = renderHook(() => useDeleteErrorFeedAlert(), { wrapper });
    await act(async () => {
      await del.result.current.mutateAsync("r-1").catch(() => {});
    });
    expect(mocks.enqueueSnackbar).toHaveBeenLastCalledWith(
      "Could not delete the alert rule.",
      { variant: "error" },
    );

    const testMut = renderHook(() => useTestErrorFeedAlert(), { wrapper });
    await act(async () => {
      await testMut.result.current.mutateAsync("r-1").catch(() => {});
    });
    expect(mocks.enqueueSnackbar).toHaveBeenLastCalledWith(
      "Test notification could not be sent.",
      { variant: "error" },
    );
  });
});
