import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

// The llm-tracing list gate (resolveTraceListSources) relies on these
// react-query v5 flags for useGetProjectDetails(id, enabled, keepPrevious):
// after a project switch the previous project's detail is placeholder data
// (isSuccess and isPlaceholderData), and a failed read drops it.

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    project: {
      projectExperimentDetail: (projectId) => `/tracer/project/${projectId}/`,
    },
  },
}));

import {
  fetchProjectDetailWithTraces,
  projectDetailWithTracesQueryKey,
  useGetProjectDetails,
} from "../project-detail";

const detailResponse = (source) => ({
  data: { status: true, result: { id: "project", source } },
});

function createQueryWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: 0 } },
  });
  function QueryWrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
}

const renderDetail = () =>
  renderHook(({ projectId }) => useGetProjectDetails(projectId, true, true), {
    initialProps: { projectId: "project-1" },
    wrapper: createQueryWrapper(),
  });

const loadFirstProject = async () => {
  mocks.get.mockResolvedValueOnce(detailResponse("observe"));
  const hook = renderDetail();
  await waitFor(() => expect(hook.result.current.isSuccess).toBe(true));
  expect(hook.result.current.isPlaceholderData).toBe(false);
  expect(hook.result.current.data?.source).toBe("observe");
  return hook;
};

afterEach(() => {
  mocks.get.mockReset();
});

describe("useGetProjectDetails placeholder flags", () => {
  it("serves the previous project's detail as placeholder after a switch", async () => {
    const { result, rerender } = await loadFirstProject();
    let resolveNext;
    mocks.get.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveNext = resolve;
      }),
    );

    rerender({ projectId: "project-2" });
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    expect(result.current.data?.source).toBe("observe");
    expect(result.current.isPlaceholderData).toBe(true);
    expect(result.current.isSuccess).toBe(true);
    expect(result.current.isError).toBe(false);

    await act(async () => {
      resolveNext(detailResponse("simulator"));
    });
    await waitFor(() => expect(result.current.isPlaceholderData).toBe(false));
    expect(result.current.isSuccess).toBe(true);
    expect(result.current.data?.source).toBe("simulator");
  });

  it("drops the placeholder when the new project's read fails", async () => {
    const { result, rerender } = await loadFirstProject();
    mocks.get.mockRejectedValueOnce(new Error("project detail failed"));

    rerender({ projectId: "project-2" });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.isPlaceholderData).toBe(false);
    expect(result.current.isSuccess).toBe(false);
    expect(result.current.data).toBeUndefined();
  });
});

describe("project detail with traces helpers", () => {
  it("requests include_has_traces while preserving caller config", async () => {
    const controller = new AbortController();
    mocks.get.mockResolvedValueOnce(detailResponse("observe"));

    await fetchProjectDetailWithTraces("project-1", {
      signal: controller.signal,
    });

    expect(mocks.get).toHaveBeenCalledWith("/tracer/project/project-1/", {
      signal: controller.signal,
      params: { include_has_traces: true },
    });
  });

  it("shares the trace-included cache key with useGetProjectDetails", async () => {
    mocks.get.mockResolvedValueOnce({
      data: {
        status: true,
        result: { id: "project-1", source: "observe", has_traces: true },
      },
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: 0 } },
    });
    function Wrapper({ children }) {
      return (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      );
    }
    Wrapper.propTypes = { children: PropTypes.node };

    const { result } = renderHook(
      () =>
        useGetProjectDetails("project-1", true, false, {
          includeHasVoiceCalls: true,
        }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mocks.get).toHaveBeenCalledWith("/tracer/project/project-1/", {
      params: { include_has_traces: true },
    });
    expect(
      queryClient.getQueryData(projectDetailWithTracesQueryKey("project-1")),
    ).toBeDefined();
    expect(projectDetailWithTracesQueryKey("project-1")).toEqual([
      "project-detail",
      "project-1",
      "voice",
    ]);
  });
});
