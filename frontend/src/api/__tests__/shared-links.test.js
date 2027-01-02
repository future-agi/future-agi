import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";
import {
  createGuardKey,
  getUncertainCreate,
  noteReadSucceeded,
  resetCreateGuard,
} from "src/components/share-dialog/createGuard";
import {
  useAddSharedLinkAccess,
  useCreateSharedLink,
  useGetSharedLinks,
  useResolveSharedLink,
  useSharedIssueSidebar,
  useSharedIssueTrace,
  useUpdateSharedLink,
} from "../shared-links";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  endpoints: {
    sharedLinks: {
      list: "/tracer/shared-links/",
      create: "/tracer/shared-links/",
      update: (id) => `/tracer/shared-links/${id}/`,
      addAccess: (id) => `/tracer/shared-links/${id}/access/`,
      resolve: (token) => `/tracer/shared/${token}/`,
      issueSidebar: (token) => `/tracer/shared/${token}/sidebar/`,
      issueTrace: (token, traceId) =>
        `/tracer/shared/${token}/traces/${traceId}/`,
    },
  },
}));

const axios = (await import("src/utils/axios")).default;

// The app's QueryClient: failed reads and writes go through the global toast.
const makeWrapper = () => {
  const queryClient = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client: queryClient }, children);
  Wrapper.propTypes = { children: PropTypes.node };
  return { queryClient, Wrapper };
};

const serverError = { statusCode: 500, result: "Internal error" };

beforeEach(() => {
  vi.clearAllMocks();
  resetCreateGuard();
});

describe("shared-links error reporting", () => {
  it("leaves a failed link list read to the share dialog", async () => {
    axios.get.mockRejectedValueOnce(serverError);
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useGetSharedLinks("trace", "trace-1"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(queryClient.getQueryCache().getAll().at(-1)?.options.meta).toEqual({
      errorHandled: true,
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("leaves a failed link resolve to the shared page's own error screen", async () => {
    axios.get.mockRejectedValueOnce({ statusCode: 401, message: "Sign in" });
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useResolveSharedLink("tok"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(queryClient.getQueryCache().getAll().at(-1)?.options.meta).toEqual({
      errorHandled: true,
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("leaves a failed link create to the share dialog", async () => {
    axios.post.mockRejectedValueOnce(serverError);
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useCreateSharedLink(), {
      wrapper: Wrapper,
    });

    await expect(
      result.current.mutateAsync({
        resource_type: "trace",
        resource_id: "trace-1",
        access_type: "restricted",
      }),
    ).rejects.toBe(serverError);
    expect(
      queryClient.getMutationCache().getAll().at(-1)?.options.meta,
    ).toEqual({ errorHandled: true });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("rereads the resource's links after a create settles, even on error", async () => {
    // A lost POST response may still have committed a link.
    axios.post.mockRejectedValueOnce(serverError);
    const { queryClient, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useCreateSharedLink(), {
      wrapper: Wrapper,
    });

    await expect(
      result.current.mutateAsync({
        resource_type: "trace",
        resource_id: "trace-1",
        access_type: "restricted",
      }),
    ).rejects.toBe(serverError);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["shared-links", "trace", "trace-1"],
    });
  });

  it("does not retry useGetSharedLinks on HTTP 403 so loading settles immediately", async () => {
    axios.get.mockRejectedValue({ statusCode: 403, message: "Forbidden" });
    // Default QueryClient without retry:false proves the hook itself disables retries.
    const queryClient = new QueryClient();
    const Wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client: queryClient }, children);
    Wrapper.propTypes = { children: PropTypes.node };

    const { result } = renderHook(
      () => useGetSharedLinks("call_execution", "call-403", { mine: true }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.isLoading).toBe(false);
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("clears createGuard and skips query invalidation on HTTP 403 create error", async () => {
    const forbiddenError = { statusCode: 403, message: "Forbidden" };
    axios.post.mockRejectedValueOnce(forbiddenError);
    const { queryClient, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useCreateSharedLink(), {
      wrapper: Wrapper,
    });
    const key = createGuardKey("call_execution", "call-403");

    await expect(
      result.current.mutateAsync({
        resource_type: "call_execution",
        resource_id: "call-403",
        access_type: "restricted",
      }),
    ).rejects.toBe(forbiddenError);

    expect(getUncertainCreate(key)).toBeNull();
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("keeps a create sent by an unmounted dialog guarded until a later read", async () => {
    // An automatic create in a drawer's ShareDialog: the drawer closes and
    // unmounts the dialog with the POST in flight.
    let commit;
    axios.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          commit = resolve;
        }),
    );
    const { Wrapper } = makeWrapper();
    const view = renderHook(() => useCreateSharedLink(), { wrapper: Wrapper });
    const key = createGuardKey("trace", "trace-unmounted");
    view.result.current.mutate({
      resource_type: "trace",
      resource_id: "trace-unmounted",
      access_type: "restricted",
    });
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(getUncertainCreate(key)).toEqual({ settledSeq: null });
    view.unmount();

    commit({ data: { result: { id: "lost", token: "synthetic-lost" } } });
    await waitFor(() =>
      expect(getUncertainCreate(key)?.settledSeq).toEqual(expect.any(Number)),
    );
    const { settledSeq } = getUncertainCreate(key);
    // Only a read that started after the write settled clears it.
    noteReadSucceeded(key, settledSeq);
    expect(getUncertainCreate(key)).not.toBeNull();
    noteReadSucceeded(key, settledSeq + 1);
    expect(getUncertainCreate(key)).toBeNull();
  });

  it("leaves a failed access update to the share dialog", async () => {
    axios.patch.mockRejectedValueOnce(serverError);
    const { queryClient, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useUpdateSharedLink(), {
      wrapper: Wrapper,
    });

    await expect(
      result.current.mutateAsync({ id: "link-1", access_type: "public" }),
    ).rejects.toBe(serverError);
    expect(
      queryClient.getMutationCache().getAll().at(-1)?.options.meta,
    ).toEqual({ errorHandled: true });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("still toasts a failed invite through the global handler", async () => {
    axios.post.mockRejectedValueOnce(serverError);
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAddSharedLinkAccess(), {
      wrapper: Wrapper,
    });

    await expect(
      result.current.mutateAsync({ linkId: "link-1", emails: ["a@b.co"] }),
    ).rejects.toBe(serverError);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ variant: "error" }),
    );
  });
});

describe("useSharedIssueTrace", () => {
  it("reads one trace through the share token and returns its result", async () => {
    axios.get.mockResolvedValueOnce({
      data: { status: true, result: { trace: { id: "trace-1" } } },
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useSharedIssueTrace("tok", "trace-1"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/shared/tok/traces/trace-1/",
    );
    expect(result.current.data).toEqual({ trace: { id: "trace-1" } });
  });

  it("serves only the first spans of a trace to a view that accepts them", async () => {
    const partial = { trace: { id: "trace-1" }, spans_truncated: true };
    axios.get.mockResolvedValue({ data: { status: true, result: partial } });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => ({
        refused: useSharedIssueTrace("tok", "trace-1"),
        accepted: useSharedIssueTrace("tok", "trace-1", {
          acceptPartial: true,
        }),
      }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.accepted.data).toEqual(partial));
    expect(result.current.refused.isError).toBe(true);
    expect(result.current.refused.data).toBeUndefined();
  });

  it("passes cluster_id when provided", async () => {
    axios.get.mockResolvedValueOnce({
      data: { status: true, result: { trace: { id: "trace-1" } } },
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => useSharedIssueTrace("tok", "trace-1", { clusterId: "E-2" }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/shared/tok/traces/trace-1/",
      { params: { cluster_id: "E-2" } },
    );
  });

  it("stays idle until a trace is picked", () => {
    const { Wrapper } = makeWrapper();
    renderHook(() => useSharedIssueTrace("tok", null), { wrapper: Wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("useSharedIssueSidebar", () => {
  it("reads the sidebar for the picked trace through the share token", async () => {
    axios.get.mockResolvedValueOnce({
      data: { status: true, result: { timeline: {} } },
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => useSharedIssueSidebar("tok", "trace-2"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith("/tracer/shared/tok/sidebar/", {
      params: { trace_id: "trace-2" },
    });
    expect(result.current.data).toEqual({ timeline: {} });
  });
});
