import React from "react";
import PropTypes from "prop-types";
import { beforeEach, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useMutation,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import useDialogGeneration from "./useDialogGeneration";
import useShareLink from "./useShareLink";
import useCopyLink from "./useCopyLink";
import { resetCreateGuard } from "./createGuard";

const mocks = vi.hoisted(() => ({
  useGetSharedLinks: vi.fn(),
  useCreateSharedLink: vi.fn(),
  useUpdateSharedLink: vi.fn(),
  write: vi.fn(),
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
const response = (token) => ({ data: { result: { token } } });
let client;
let requests;
let clipboard;

function QueryWrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
QueryWrapper.propTypes = { children: PropTypes.node.isRequired };

function useLink({ open = true, resourceId = "trace-1" }) {
  const generation = useDialogGeneration(open, `trace|${resourceId}`);
  return useShareLink({ open, resourceId, resourceType: "trace", generation });
}

function useCopy({ url = "https://example.test/shared/old", open = true }) {
  const generation = useDialogGeneration(open, "trace|trace-1");
  return useCopyLink({ url, ready: open && Boolean(url), generation });
}

beforeEach(() => {
  vi.clearAllMocks();
  resetCreateGuard();
  client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  requests = [];
  mocks.write.mockImplementation(() => {
    const request = deferred();
    requests.push(request);
    return request.promise;
  });
  // Real mutation observers ensure an unrelated mutation cannot swallow the
  // earlier resource's completion (as per-call mutate callbacks would).
  mocks.useUpdateSharedLink.mockImplementation(function useLifecycleMutation() {
    return useMutation({ mutationFn: mocks.write });
  });
  const queries = new Map();
  mocks.useGetSharedLinks.mockImplementation((_type, id) => {
    if (!queries.has(id)) {
      const data = [{ id: `link-${id}`, resource_id: id, is_active: true }];
      queries.set(id, {
        data,
        dataUpdatedAt: 1,
        refetch: vi.fn(async () => ({ data })),
      });
    }
    return queries.get(id);
  });
  mocks.useCreateSharedLink.mockReturnValue({
    mutate: vi.fn(),
    reset: vi.fn(),
  });
  clipboard = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: clipboard },
  });
});

it.each(["resolve", "reject"])(
  "blocks overlapping lifecycle requests after close/reopen until %s",
  async (outcome) => {
    const view = renderHook(useLink, {
      initialProps: { open: true },
      wrapper: QueryWrapper,
    });
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    act(() => {
      void view.result.current.rotate();
    });
    await waitFor(() => expect(requests).toHaveLength(1));
    view.rerender({ open: false });
    view.rerender({ open: true });
    await waitFor(() => expect(view.result.current.verifying).toBe(false));
    expect(view.result.current.lifecycleBusy).toBe(true);
    expect(view.result.current.blocked).toBe(true);
    act(() => {
      void view.result.current.rotate();
      void view.result.current.revoke();
    });
    expect(mocks.write).toHaveBeenCalledTimes(1);
    await act(async () => {
      requests[0][outcome](
        outcome === "resolve" ? response("stale") : new Error("lost"),
      );
    });
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    expect(view.result.current.tokenUrl).toBeNull();
    act(() => {
      void view.result.current.rotate();
    });
    await waitFor(() => expect(requests).toHaveLength(2));
    await act(async () => {
      requests[1].resolve(response("current"));
    });
    expect(view.result.current.tokenUrl).toContain("/shared/current");
  },
);

it.each(["old-first", "new-first"])(
  "settles resource-specific locks independently with %s completion",
  async (order) => {
    const view = renderHook(useLink, {
      initialProps: { resourceId: "trace-1" },
      wrapper: QueryWrapper,
    });
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    act(() => {
      void view.result.current.rotate();
    });
    await waitFor(() => expect(requests).toHaveLength(1));
    view.rerender({ resourceId: "trace-2" });
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    act(() => {
      void view.result.current.rotate();
    });
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(mocks.write.mock.calls.map(([variables]) => variables.id)).toEqual([
      "link-trace-1",
      "link-trace-2",
    ]);
    if (order === "old-first") {
      await act(async () => {
        requests[0].resolve(response("old"));
      });
      expect(view.result.current.lifecycleBusy).toBe(true);
      act(() => {
        void view.result.current.rotate();
      });
      expect(mocks.write).toHaveBeenCalledTimes(2);
      expect(view.result.current.tokenUrl).toBeNull();
      await act(async () => {
        requests[1].resolve(response("new"));
      });
      await waitFor(() => expect(view.result.current.blocked).toBe(false));
      expect(view.result.current.tokenUrl).toContain("/shared/new");
      view.rerender({ resourceId: "trace-1" });
    } else {
      await act(async () => {
        requests[1].resolve(response("new"));
      });
      await waitFor(() => expect(view.result.current.blocked).toBe(false));
      view.rerender({ resourceId: "trace-1" });
      await waitFor(() => expect(view.result.current.verifying).toBe(false));
      expect(view.result.current.lifecycleBusy).toBe(true);
      act(() => {
        void view.result.current.rotate();
      });
      expect(mocks.write).toHaveBeenCalledTimes(2);
      await act(async () => {
        requests[0].resolve(response("old"));
      });
    }
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    expect(view.result.current.tokenUrl).toBeNull();
    act(() => {
      void view.result.current.rotate();
    });
    await waitFor(() => expect(requests).toHaveLength(3));
    await act(async () => {
      requests[2].resolve(response("current"));
    });
    expect(view.result.current.tokenUrl).toContain("/shared/current");
  },
);

function freshCreateSetup() {
  const freshRequests = [];
  const createWrite = vi.fn(() => {
    const request = deferred();
    freshRequests.push(request);
    return request.promise;
  });
  mocks.useCreateSharedLink.mockImplementation(function useCreateMutation() {
    return useMutation({ mutationFn: createWrite });
  });
  const old = {
    id: "old",
    resource_id: "trace-1",
    is_active: true,
    token: "old-bearer",
  };
  const query = {
    data: [old],
    dataUpdatedAt: 1,
    refetch: vi.fn(async () => ({ data: query.data })),
  };
  mocks.useGetSharedLinks.mockImplementation(() => query);
  return { freshRequests, createWrite, old, query };
}

it("keeps every revoked ID hidden across fresh creates, rereads and resource switches", async () => {
  const { freshRequests, createWrite, old, query } = freshCreateSetup();
  const view = renderHook(useLink, { initialProps: {}, wrapper: QueryWrapper });
  await waitFor(() => expect(view.result.current.blocked).toBe(false));
  act(() => {
    void view.result.current.revoke();
  });
  await waitFor(() => expect(requests).toHaveLength(1));
  await act(async () => requests[0].resolve({}));
  expect(view.result.current.shareLink).toBeNull();
  expect(view.result.current.canCreateFresh).toBe(true);
  await act(async () => view.result.current.retry());
  expect(createWrite).not.toHaveBeenCalled();
  act(() => {
    void view.result.current.createFresh();
    void view.result.current.createFresh();
  });
  await waitFor(() => expect(freshRequests).toHaveLength(1));
  const fresh = { ...old, id: "fresh", token: "fresh-bearer" };
  await act(async () => freshRequests[0].resolve({ data: { result: fresh } }));
  expect(view.result.current.tokenUrl).toContain("/shared/fresh-bearer");
  query.data = [old, fresh];
  view.rerender({});
  act(() => {
    void view.result.current.revoke();
  });
  await waitFor(() => expect(requests).toHaveLength(2));
  await act(async () => requests[1].resolve({}));
  expect(view.result.current.shareLink).toBeNull();
  expect(view.result.current.tokenUrl).toBeNull();
  await act(async () => view.result.current.retry());
  expect(createWrite).toHaveBeenCalledTimes(1);
  query.data = [{ id: "other", is_active: false }];
  view.rerender({ resourceId: "trace-2" });
  query.data = [old, fresh];
  view.rerender({ resourceId: "trace-1" });
  await waitFor(() => expect(view.result.current.blocked).toBe(false));
  expect(view.result.current.shareLink).toBeNull();
  query.data = [];
  await act(async () => view.result.current.retry());
  expect(createWrite).toHaveBeenCalledTimes(1);
  expect(view.result.current.canCreateFresh).toBe(true);
});

it.each(["close", "switch", "unmount"])(
  "ignores fresh-create completion after %s without duplicate writes",
  async (exit) => {
    const { freshRequests, createWrite, old, query } = freshCreateSetup();
    query.data = [{ ...old, is_active: false }];
    const view = renderHook(useLink, {
      initialProps: {},
      wrapper: QueryWrapper,
    });
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    act(() => {
      void view.result.current.createFresh();
    });
    await waitFor(() => expect(freshRequests).toHaveLength(1));
    if (exit === "unmount") view.unmount();
    else if (exit === "switch") view.rerender({ resourceId: "trace-2" });
    else {
      view.rerender({ open: false });
      view.rerender({ open: true });
      await waitFor(() => expect(view.result.current.verifying).toBe(false));
      expect(view.result.current.blocked).toBe(true);
      act(() => {
        void view.result.current.createFresh();
      });
      expect(createWrite).toHaveBeenCalledTimes(1);
    }
    const reads = query.refetch.mock.calls.length;
    await act(async () =>
      freshRequests[0].resolve({
        data: { result: { ...old, id: "late", token: "late-bearer" } },
      }),
    );
    // The settled write is rechecked only by the reopened dialog for the
    // same resource; a closed or switched dialog leaves it to invalidation.
    await waitFor(() =>
      expect(query.refetch).toHaveBeenCalledTimes(
        exit === "close" ? reads + 1 : reads,
      ),
    );
    if (exit !== "unmount") {
      await waitFor(() => expect(view.result.current.blocked).toBe(false));
      expect(view.result.current.tokenUrl).toBeNull();
      expect(view.result.current.shareLink).toBeNull();
    }
  },
);

async function reopenDuringFreshCreate() {
  const setup = freshCreateSetup();
  const { freshRequests, old, query } = setup;
  query.data = [{ ...old, is_active: false }];
  const view = renderHook(useLink, { initialProps: {}, wrapper: QueryWrapper });
  await waitFor(() => expect(view.result.current.canCreateFresh).toBe(true));
  act(() => {
    void view.result.current.createFresh();
  });
  await waitFor(() => expect(freshRequests).toHaveLength(1));
  view.rerender({ open: false });
  // The reopen read lands before the POST commits: the list is empty.
  query.data = [];
  view.rerender({ open: true });
  await waitFor(() => expect(view.result.current.verifying).toBe(false));
  expect(view.result.current.canCreateFresh).toBe(false);
  return { ...setup, view };
}

it("keeps a lost fresh-create response after reopen uncertain until a reread started after it settles", async () => {
  const { freshRequests, createWrite, query, view } =
    await reopenDuringFreshCreate();
  const reads = query.refetch.mock.calls.length;
  const reread = deferred();
  query.refetch.mockImplementationOnce(() => reread.promise);
  await act(async () => freshRequests[0].reject(new Error("lost")));
  // The POST may have committed: no second create, Recheck instead.
  expect(view.result.current.canCreateFresh).toBe(false);
  expect(view.result.current.notice?.action).toBe("Recheck");
  act(() => {
    void view.result.current.createFresh();
  });
  expect(createWrite).toHaveBeenCalledTimes(1);
  // The reread after the write settles fails: still uncertain.
  await waitFor(() => expect(query.refetch).toHaveBeenCalledTimes(reads + 1));
  await act(async () => reread.resolve({ isError: true }));
  expect(view.result.current.canCreateFresh).toBe(false);
  act(() => {
    void view.result.current.createFresh();
  });
  expect(createWrite).toHaveBeenCalledTimes(1);
  // A successful reread shows the committed link, without a bearer.
  const committed = {
    id: "committed",
    resource_id: "trace-1",
    is_active: true,
  };
  query.data = [committed];
  await act(async () => view.result.current.retry());
  view.rerender({ open: true });
  expect(view.result.current.shareLink?.id).toBe("committed");
  expect(view.result.current.tokenUrl).toBeNull();
  expect(view.result.current.canCreateFresh).toBe(false);
  expect(createWrite).toHaveBeenCalledTimes(1);
});

it("never shows a fresh-create bearer that arrives after reopen and rereads the list", async () => {
  const { freshRequests, createWrite, query, view } =
    await reopenDuringFreshCreate();
  const reads = query.refetch.mock.calls.length;
  const late = { id: "late", resource_id: "trace-1", is_active: true };
  query.data = [late];
  await act(async () =>
    freshRequests[0].resolve({
      data: { result: { ...late, token: "synthetic-late-bearer" } },
    }),
  );
  await waitFor(() => expect(query.refetch).toHaveBeenCalledTimes(reads + 1));
  view.rerender({ open: true });
  expect(view.result.current.shareLink?.id).toBe("late");
  expect(view.result.current.tokenUrl).toBeNull();
  expect(view.result.current.canCreateFresh).toBe(false);
  expect(createWrite).toHaveBeenCalledTimes(1);
});

it("only rereads when previously inactive trace metadata disappears", async () => {
  const { createWrite, old, query } = freshCreateSetup();
  query.data = [{ ...old, is_active: false }];
  const view = renderHook(useLink, { initialProps: {}, wrapper: QueryWrapper });
  await waitFor(() => expect(view.result.current.blocked).toBe(false));
  query.data = [];
  await act(async () => view.result.current.retry());
  expect(createWrite).not.toHaveBeenCalled();
  expect(view.result.current.canCreateFresh).toBe(true);
});

it("rechecks an uncertain fresh create without silently writing again", async () => {
  const { freshRequests, createWrite, old, query } = freshCreateSetup();
  query.data = [{ ...old, is_active: false }];
  const view = renderHook(useLink, { initialProps: {}, wrapper: QueryWrapper });
  await waitFor(() => expect(view.result.current.blocked).toBe(false));
  act(() => {
    void view.result.current.createFresh();
  });
  await waitFor(() => expect(freshRequests).toHaveLength(1));
  await act(async () => freshRequests[0].reject(new Error("lost")));
  expect(view.result.current.notice.action).toBe("Recheck");
  query.data = [];
  await act(async () => view.result.current.retry());
  expect(createWrite).toHaveBeenCalledTimes(1);
  expect(view.result.current.canCreateFresh).toBe(true);
});

const revisionRow = {
  id: "link-r",
  resource_id: "trace-1",
  is_active: true,
  token_revision: 1,
};

it.each([
  ["a higher revision", { token_revision: 3 }],
  ["no revision", { token_revision: undefined }],
])(
  "drops a rotated bearer once a later read shows %s for the link",
  async (_label, change) => {
    const query = {
      data: [revisionRow],
      dataUpdatedAt: 1,
      refetch: vi.fn(async () => ({ data: query.data })),
    };
    mocks.useGetSharedLinks.mockImplementation(() => query);
    const view = renderHook(useLink, {
      initialProps: {},
      wrapper: QueryWrapper,
    });
    await waitFor(() => expect(view.result.current.blocked).toBe(false));
    act(() => {
      void view.result.current.rotate();
    });
    await waitFor(() => expect(requests).toHaveLength(1));
    await act(async () =>
      requests[0].resolve({
        data: {
          result: {
            ...revisionRow,
            token: "synthetic-mine",
            token_revision: 2,
          },
        },
      }),
    );
    // The list still holds the read from before this rotation.
    expect(view.result.current.tokenUrl).toContain("/shared/synthetic-mine");
    query.data = [{ ...revisionRow, token_revision: 2 }];
    query.dataUpdatedAt = Date.now() + 1000;
    view.rerender({});
    expect(view.result.current.tokenUrl).toContain("/shared/synthetic-mine");
    // Another session rotated: same link ID, different revision.
    query.data = [{ ...revisionRow, ...change }];
    query.dataUpdatedAt = Date.now() + 2000;
    view.rerender({});
    expect(view.result.current.shareLink?.id).toBe("link-r");
    expect(view.result.current.tokenUrl).toBeNull();
  },
);

it("drops a freshly created bearer once a later read shows it was rotated elsewhere", async () => {
  const { freshRequests, old, query } = freshCreateSetup();
  const inactive = { ...old, is_active: false, token: undefined };
  query.data = [inactive];
  const view = renderHook(useLink, { initialProps: {}, wrapper: QueryWrapper });
  await waitFor(() => expect(view.result.current.canCreateFresh).toBe(true));
  act(() => {
    void view.result.current.createFresh();
  });
  await waitFor(() => expect(freshRequests).toHaveLength(1));
  const fresh = { ...revisionRow, id: "fresh" };
  await act(async () =>
    freshRequests[0].resolve({
      data: { result: { ...fresh, token: "synthetic-created" } },
    }),
  );
  expect(view.result.current.tokenUrl).toContain("/shared/synthetic-created");
  query.data = [inactive, fresh];
  query.dataUpdatedAt = Date.now() + 1000;
  view.rerender({});
  expect(view.result.current.tokenUrl).toContain("/shared/synthetic-created");
  query.data = [inactive, { ...fresh, token_revision: 2 }];
  query.dataUpdatedAt = Date.now() + 2000;
  view.rerender({});
  expect(view.result.current.shareLink?.id).toBe("fresh");
  expect(view.result.current.tokenUrl).toBeNull();
});

it("clears Copied when rotation changes the URL within the same generation", async () => {
  const view = renderHook(useCopy, { initialProps: {} });
  await act(async () => {
    await view.result.current.copy();
  });
  expect(view.result.current.copied).toBe(true);
  view.rerender({ url: "https://example.test/shared/new" });
  expect(view.result.current.copied).toBe(false);
  await act(async () => {
    await view.result.current.copy();
  });
  expect(clipboard).toHaveBeenLastCalledWith("https://example.test/shared/new");
  expect(view.result.current.copied).toBe(true);
});

it.each(["resolve", "reject"])(
  "ignores an old URL clipboard %s without unlocking the new URL copy",
  async (outcome) => {
    const oldCopy = deferred();
    const newCopy = deferred();
    clipboard
      .mockReturnValueOnce(oldCopy.promise)
      .mockReturnValueOnce(newCopy.promise);
    const view = renderHook(useCopy, { initialProps: {} });
    act(() => {
      void view.result.current.copy();
    });
    view.rerender({ url: "https://example.test/shared/new" });
    act(() => {
      void view.result.current.copy();
    });
    expect(clipboard).toHaveBeenCalledTimes(2);
    await act(async () => {
      oldCopy[outcome](new Error("old clipboard result"));
    });
    expect(view.result.current.copied).toBe(false);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    act(() => {
      void view.result.current.copy();
    });
    expect(clipboard).toHaveBeenCalledTimes(2);
    await act(async () => {
      newCopy.resolve();
    });
    expect(view.result.current.copied).toBe(true);
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Link copied!",
      expect.any(Object),
    );
  },
);

it("ignores a pending copy after close/reopen even if the URL stays the same", async () => {
  const oldCopy = deferred();
  clipboard.mockReturnValueOnce(oldCopy.promise);
  const view = renderHook(useCopy, { initialProps: { open: true } });
  act(() => {
    void view.result.current.copy();
  });
  view.rerender({ open: false });
  view.rerender({ open: true });
  await act(async () => {
    oldCopy.resolve();
  });
  expect(view.result.current.copied).toBe(false);
  expect(enqueueSnackbar).not.toHaveBeenCalled();
});
