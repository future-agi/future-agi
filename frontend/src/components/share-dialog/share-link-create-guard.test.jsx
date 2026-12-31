// R5: the uncertain-create guard belongs to the resource, not to one mounted
// dialog. A drawer that unmounts its ShareDialog mid-POST must not let a
// remount of the same resource create again until a read that started after
// the write settled succeeds.
import React from "react";
import PropTypes from "prop-types";
import { beforeEach, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useMutation,
} from "@tanstack/react-query";
import useDialogGeneration from "./useDialogGeneration";
import useShareLink from "./useShareLink";
import { describeLinkError } from "./shareLinkHelpers";
import {
  createGuardKey,
  getUncertainCreate,
  markCreatePending,
  markCreateSettled,
  resetCreateGuard,
} from "./createGuard";

const mocks = vi.hoisted(() => ({
  useGetSharedLinks: vi.fn(),
  useCreateSharedLink: vi.fn(),
  useUpdateSharedLink: vi.fn(),
}));
vi.mock("src/api/shared-links", () => mocks);
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

let client;
let posts;
let createWrite;
let query;

function QueryWrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
QueryWrapper.propTypes = { children: PropTypes.node.isRequired };

function useLink({ open = true, resourceId }) {
  const generation = useDialogGeneration(open, `trace|${resourceId}`);
  return useShareLink({ open, resourceId, resourceType: "trace", generation });
}

beforeEach(() => {
  vi.clearAllMocks();
  resetCreateGuard();
  client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  posts = [];
  createWrite = vi.fn(() => {
    const request = deferred();
    posts.push(request);
    return request.promise;
  });
  // Auto-create and explicit create both go through this one POST.
  mocks.useCreateSharedLink.mockImplementation(function useCreateMutation() {
    return useMutation({ mutationFn: createWrite });
  });
  mocks.useUpdateSharedLink.mockImplementation(function useLifecycleMutation() {
    return useMutation({ mutationFn: vi.fn() });
  });
  query = {
    data: [],
    dataUpdatedAt: 1,
    refetch: vi.fn(async () => ({ data: query.data })),
  };
  mocks.useGetSharedLinks.mockImplementation(() => query);
});

const mount = (resourceId) =>
  renderHook(useLink, { initialProps: { resourceId }, wrapper: QueryWrapper });

async function startCreateThenUnmount(resourceId) {
  const revoked = { id: `old-${resourceId}`, resource_id: resourceId };
  query.data = [{ ...revoked, is_active: false }];
  const first = mount(resourceId);
  await waitFor(() => expect(first.result.current.canCreateFresh).toBe(true));
  act(() => {
    void first.result.current.createFresh();
  });
  await waitFor(() => expect(posts).toHaveLength(1));
  // The drawer closes: the dialog unmounts with the POST in flight.
  first.unmount();
  return revoked;
}

it.each(["before", "after"])(
  "blocks a second POST after unmount/remount %s the lost create settles",
  async (when) => {
    const resourceId = `trace-guard-${when}`;
    await startCreateThenUnmount(resourceId);
    const committed = { id: "committed", resource_id: resourceId };
    if (when === "after") {
      // Nobody observes the response; the server did commit it.
      await act(async () =>
        posts[0].resolve({
          data: { result: { ...committed, token: "synthetic-lost" } },
        }),
      );
    }
    // Reads after the commit fail; (before) the remount's read lands before
    // the POST commits and sees an empty list.
    const failReads = () =>
      query.refetch.mockImplementation(async () => ({ isError: true }));
    if (when === "after") failReads();
    query.data = [];
    const second = mount(resourceId);
    await waitFor(() => expect(second.result.current.verifying).toBe(false));
    expect(second.result.current.canCreateFresh).toBe(false);
    act(() => {
      void second.result.current.createFresh();
    });
    expect(createWrite).toHaveBeenCalledTimes(1);

    if (when === "before") {
      failReads();
      const reads = query.refetch.mock.calls.length;
      await act(async () =>
        posts[0].resolve({
          data: { result: { ...committed, token: "synthetic-lost" } },
        }),
      );
      // A read after the write settled is attempted, fails: still guarded.
      await waitFor(() =>
        expect(query.refetch.mock.calls.length).toBeGreaterThan(reads),
      );
      expect(second.result.current.canCreateFresh).toBe(false);
      act(() => {
        void second.result.current.createFresh();
      });
    }
    expect(createWrite).toHaveBeenCalledTimes(1);
    expect(second.result.current.notice?.action).toBe("Recheck");
    expect(second.result.current.tokenUrl).toBeNull();

    // A successful post-settle read shows the committed link, no bearer.
    query.data = [{ ...committed, is_active: true }];
    query.refetch.mockImplementation(async () => ({ data: query.data }));
    await act(async () => second.result.current.retry());
    second.rerender({ resourceId });
    expect(second.result.current.shareLink?.id).toBe("committed");
    expect(second.result.current.tokenUrl).toBeNull();
    expect(createWrite).toHaveBeenCalledTimes(1);
  },
);

it("allows a create again once a post-settle read shows nothing was committed", async () => {
  const resourceId = "trace-guard-rolled-back";
  await startCreateThenUnmount(resourceId);
  query.data = [];
  const second = mount(resourceId);
  await waitFor(() => expect(second.result.current.verifying).toBe(false));
  expect(second.result.current.canCreateFresh).toBe(false);
  await act(async () => posts[0].reject(new Error("lost")));
  await waitFor(() => expect(second.result.current.verifying).toBe(false));
  await act(async () => second.result.current.retry());
  await waitFor(() => expect(createWrite).toHaveBeenCalledTimes(2));
});

it("keeps other resources independent of an uncertain create", async () => {
  await startCreateThenUnmount("trace-guard-busy");
  query.data = [{ id: "x", resource_id: "trace-guard-free", is_active: false }];
  const other = mount("trace-guard-free");
  await waitFor(() => expect(other.result.current.canCreateFresh).toBe(true));
});

it("describes a 409 on create as an existing link to recheck", async () => {
  const message = describeLinkError({ statusCode: 409 }, "create");
  expect(message).toMatch(/already has an active share link/i);
  expect(message).not.toMatch(/connection/i);

  const conflict = Object.assign(new Error("conflict"), { statusCode: 409 });
  createWrite.mockImplementationOnce(() => Promise.reject(conflict));
  const view = mount("trace-guard-conflict");
  await waitFor(() => expect(createWrite).toHaveBeenCalledTimes(1));
  await waitFor(() =>
    expect(view.result.current.notice?.message).toMatch(/already has/i),
  );
  expect(view.result.current.notice.action).toBe("Recheck");
});

it("clears createGuard on HTTP 403 create error without hanging or re-triggering auto-create", async () => {
  const forbidden = Object.assign(new Error("forbidden"), { statusCode: 403 });
  mocks.useCreateSharedLink.mockImplementation(function useGuardedCreate() {
    return useMutation({
      mutationFn: createWrite,
      onMutate: (variables) => {
        markCreatePending(
          createGuardKey(
            variables.resource_type,
            variables.resource_id,
            variables.project_id,
          ),
        );
      },
      onSettled: (_data, _error, variables) => {
        // Simulate unguarded settle to prove useShareLink also clears createGuard on isError.
        markCreateSettled(
          createGuardKey(
            variables.resource_type,
            variables.resource_id,
            variables.project_id,
          ),
          false,
        );
      },
    });
  });

  const resourceId = "trace-guard-403";
  createWrite.mockImplementationOnce(() => Promise.reject(forbidden));
  const view = mount(resourceId);

  await waitFor(() => expect(createWrite).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(view.result.current.permissionDenied).toBe(true));
  expect(view.result.current.generating).toBe(false);
  expect(view.result.current.loading).toBe(false);
  expect(view.result.current.notice).toMatchObject({
    message:
      "Sharing needs edit access to this workspace. Ask a workspace admin for Member access.",
    action: null,
  });
  expect(getUncertainCreate(createGuardKey("trace", resourceId))).toBeNull();
  // Auto-create must not re-fire once the guard clears.
  await act(async () => {});
  expect(createWrite).toHaveBeenCalledTimes(1);
});
