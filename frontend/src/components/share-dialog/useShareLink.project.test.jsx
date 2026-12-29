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
import { isHashedResourceType } from "./shareLinkHelpers";
import {
  createGuardKey,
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

function useLink({
  open = true,
  resourceType = "trace",
  resourceId,
  projectId,
}) {
  const generation = useDialogGeneration(
    open,
    createGuardKey(
      resourceType,
      resourceId,
      isHashedResourceType(resourceType) ? projectId : undefined,
    ),
  );
  return useShareLink({
    open,
    resourceType,
    resourceId,
    projectId,
    generation,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  resetCreateGuard();
  client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  posts = [];
  createWrite = vi.fn((variables) => {
    const request = deferred();
    posts.push({ request, variables });
    return request.promise;
  });
  mocks.useCreateSharedLink.mockImplementation(function useCreateMutation() {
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

it("sends project_id on trace list and auto-create and clears the same guard key", async () => {
  const view = renderHook(useLink, {
    initialProps: { resourceId: "trace-1", projectId: "proj-a" },
    wrapper: QueryWrapper,
  });

  expect(mocks.useGetSharedLinks).toHaveBeenCalledWith("trace", "trace-1", {
    mine: true,
    projectId: "proj-a",
  });

  await waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0].variables).toEqual({
    resource_type: "trace",
    resource_id: "trace-1",
    access_type: "restricted",
    project_id: "proj-a",
  });

  await act(async () =>
    posts[0].request.resolve({
      data: {
        result: {
          id: "link-a",
          resource_type: "trace",
          resource_id: "trace-1",
          is_active: true,
          token: "tok-a",
        },
      },
    }),
  );

  await waitFor(() => expect(view.result.current.shareLink?.id).toBe("link-a"));
  expect(view.result.current.notice).toBeNull();
});

it("omits project_id for non-trace resources and keeps type|id guard key", async () => {
  expect(createGuardKey("dashboard", "dash-1")).toBe("dashboard|dash-1");
  expect(createGuardKey("trace", "trace-1", "proj-a")).toBe(
    "trace|trace-1|proj-a",
  );

  renderHook(useLink, {
    initialProps: {
      resourceType: "dashboard",
      resourceId: "dash-1",
      projectId: "proj-a",
    },
    wrapper: QueryWrapper,
  });

  expect(mocks.useGetSharedLinks).toHaveBeenCalledWith("dashboard", "dash-1", {
    mine: true,
    projectId: undefined,
  });
  await waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0].variables).toEqual({
    resource_type: "dashboard",
    resource_id: "dash-1",
    access_type: "restricted",
  });
});

it("isolates pending creates and resets generation when switching projects for the same trace", async () => {
  markCreatePending(createGuardKey("trace", "trace-same", "proj-b"));

  const view = renderHook(useLink, {
    initialProps: { resourceId: "trace-same", projectId: "proj-a" },
    wrapper: QueryWrapper,
  });

  await waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0].variables.project_id).toBe("proj-a");

  await act(async () =>
    posts[0].request.resolve({
      data: {
        result: {
          id: "link-a",
          resource_type: "trace",
          resource_id: "trace-same",
          is_active: true,
          token: "tok-a",
        },
      },
    }),
  );
  await waitFor(() => expect(view.result.current.shareLink?.id).toBe("link-a"));

  // Switching the mounted dialog from proj-a to proj-c resets generation and
  // does not display proj-a's created link.
  view.rerender({ resourceId: "trace-same", projectId: "proj-c" });
  await waitFor(() => expect(posts).toHaveLength(2));
  expect(posts[1].variables.project_id).toBe("proj-c");
  expect(view.result.current.shareLink).toBeNull();
});

it("sends project_id on session list and auto-create and clears the same guard key", async () => {
  const view = renderHook(useLink, {
    initialProps: {
      resourceType: "session",
      resourceId: "session-1",
      projectId: "proj-a",
    },
    wrapper: QueryWrapper,
  });

  expect(mocks.useGetSharedLinks).toHaveBeenCalledWith("session", "session-1", {
    mine: true,
    projectId: "proj-a",
  });

  await waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0].variables).toEqual({
    resource_type: "session",
    resource_id: "session-1",
    access_type: "restricted",
    project_id: "proj-a",
  });

  await act(async () =>
    posts[0].request.resolve({
      data: {
        result: {
          id: "session-link-a",
          resource_type: "session",
          resource_id: "session-1",
          is_active: true,
          token: "tok-session-a",
        },
      },
    }),
  );

  await waitFor(() =>
    expect(view.result.current.shareLink?.id).toBe("session-link-a"),
  );
  expect(view.result.current.tokenUrl).toBe(
    `${window.location.origin}/shared/tok-session-a`,
  );
  expect(view.result.current.notice).toBeNull();
});
