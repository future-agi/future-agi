import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useCreateGraph, useDeleteGraphs, useUpdateGraph } from "../graphs";
import {
  useActivateVersion,
  useCreateVersion,
  useDeleteVersion,
  useSaveDraftVersion,
} from "../versions";
import { useUpdateDatasetCell } from "../dataset-execution";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: vi.fn(),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
  };
});

function createHarness() {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return { client, invalidateSpy, wrapper: Wrapper };
}

describe("agent-playground mutation hooks", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it.each([
    ["useUpdateGraph", useUpdateGraph, { id: "g-1", name: "Renamed" }],
    ["useDeleteGraphs", useDeleteGraphs, { ids: ["g-1"] }],
    ["useDeleteVersion", useDeleteVersion, { graphId: "g-1", versionId: "v" }],
    [
      "useActivateVersion",
      useActivateVersion,
      { graphId: "g-1", versionId: "v" },
    ],
    [
      "useUpdateDatasetCell",
      useUpdateDatasetCell,
      { graphId: "g-1", cellId: "c-1", value: "hello" },
    ],
    ["useCreateGraph", useCreateGraph, undefined],
  ])(
    "%s reports success without waiting for the reload",
    async (_name, useHook, variables) => {
      const response = { data: { result: { id: "g-1", name: "Agent" } } };
      axios.post.mockResolvedValue(response);
      axios.patch.mockResolvedValue(response);
      axios.put.mockResolvedValue(response);
      axios.delete.mockResolvedValue(response);
      const { invalidateSpy, wrapper } = createHarness();
      invalidateSpy.mockReturnValue(new Promise(() => {}));
      const callerOnSuccess = vi.fn();

      const { result } = renderHook(
        () => useHook({ onSuccess: callerOnSuccess }),
        { wrapper },
      );
      act(() => result.current.mutate(variables));

      await waitFor(() => expect(callerOnSuccess).toHaveBeenCalled());
    },
  );

  it("useUpdateGraph invalidates graph detail and graphs list even when caller supplies onSuccess", async () => {
    const response = { data: { result: { id: "g-1", name: "Renamed" } } };
    axios.patch.mockResolvedValue(response);
    const { invalidateSpy, wrapper } = createHarness();
    const callerOnSuccess = vi.fn();

    const { result } = renderHook(
      () => useUpdateGraph({ onSuccess: callerOnSuccess }),
      { wrapper },
    );

    await act(async () => {
      await result.current.mutateAsync({ id: "g-1", name: "Renamed" });
    });

    expect(axios.patch).toHaveBeenCalledWith(
      endpoints.agentPlayground.updateGraph("g-1"),
      { name: "Renamed" },
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graph", "g-1"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graphs"],
    });
    expect(callerOnSuccess).toHaveBeenCalledWith(
      response,
      { id: "g-1", name: "Renamed" },
      undefined,
    );
  });

  it("useCreateGraph invalidates graphs list, updates store, navigates, and calls onSuccess", async () => {
    axios.post.mockResolvedValue({
      data: {
        result: {
          id: "g-new",
          name: "Agent 1",
          active_version: { id: "v-1", version_number: 1, status: "draft" },
        },
      },
    });
    const { invalidateSpy, wrapper } = createHarness();
    const navigate = vi.fn();
    const setCurrentAgent = vi.fn();
    const callerOnSuccess = vi.fn();

    const { result } = renderHook(
      () =>
        useCreateGraph({
          navigate,
          setCurrentAgent,
          onSuccess: callerOnSuccess,
        }),
      { wrapper },
    );

    await act(async () => {
      await result.current.mutateAsync();
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graphs"],
    });
    expect(setCurrentAgent).toHaveBeenCalledWith(
      expect.objectContaining({ id: "g-new", version_id: "v-1" }),
    );
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/agents/playground/g-new/build?version=v-1",
    );
    expect(callerOnSuccess).toHaveBeenCalledWith(
      expect.objectContaining({ id: "g-new", version_id: "v-1" }),
    );
  });

  it("useCreateGraph omits ?version= when active_version is absent", async () => {
    axios.post.mockResolvedValue({
      data: {
        result: {
          id: "g-no-ver",
          name: "Agent 2",
          active_version: null,
        },
      },
    });
    const { wrapper } = createHarness();
    const navigate = vi.fn();

    const { result } = renderHook(() => useCreateGraph({ navigate }), {
      wrapper,
    });

    await act(async () => {
      await result.current.mutateAsync();
    });

    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/agents/playground/g-no-ver/build",
    );
  });

  it("useDeleteGraphs invalidates graphs list and runs caller onSuccess", async () => {
    const response = { data: { status: true } };
    axios.post.mockResolvedValue(response);
    const { invalidateSpy, wrapper } = createHarness();
    const callerOnSuccess = vi.fn();

    const { result } = renderHook(
      () => useDeleteGraphs({ onSuccess: callerOnSuccess }),
      { wrapper },
    );

    await act(async () => {
      await result.current.mutateAsync({ ids: ["g-1"] });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graphs"],
    });
    expect(callerOnSuccess).toHaveBeenCalledWith(
      response,
      { ids: ["g-1"] },
      undefined,
    );
  });

  it("useDeleteVersion preserves graph-versions invalidation when caller passes onSuccess", async () => {
    const response = { data: { status: true } };
    axios.delete.mockResolvedValue(response);
    const { invalidateSpy, wrapper } = createHarness();
    const callerOnSuccess = vi.fn();

    const { result } = renderHook(
      () => useDeleteVersion({ onSuccess: callerOnSuccess }),
      { wrapper },
    );

    await act(async () => {
      await result.current.mutateAsync({ graphId: "g-1", versionId: "v-2" });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graph-versions", "g-1"],
    });
    expect(callerOnSuccess).toHaveBeenCalledWith(
      response,
      { graphId: "g-1", versionId: "v-2" },
      undefined,
    );
  });

  it("useActivateVersion preserves all version/graph invalidations when caller passes onSuccess", async () => {
    const response = { data: { status: true } };
    axios.post.mockResolvedValue(response);
    const { invalidateSpy, wrapper } = createHarness();
    const callerOnSuccess = vi.fn();

    const { result } = renderHook(
      () => useActivateVersion({ onSuccess: callerOnSuccess }),
      { wrapper },
    );

    await act(async () => {
      await result.current.mutateAsync({ graphId: "g-1", versionId: "v-3" });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graph", "g-1"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graph-versions", "g-1"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "version-detail", "g-1"],
    });
    expect(callerOnSuccess).toHaveBeenCalledWith(
      response,
      { graphId: "g-1", versionId: "v-3" },
      undefined,
    );
  });

  it("useUpdateDatasetCell preserves graph-dataset invalidation when caller passes onSuccess", async () => {
    const response = { data: { status: true } };
    axios.put.mockResolvedValue(response);
    const { invalidateSpy, wrapper } = createHarness();
    const callerOnSuccess = vi.fn();

    const { result } = renderHook(
      () => useUpdateDatasetCell({ onSuccess: callerOnSuccess }),
      { wrapper },
    );

    await act(async () => {
      await result.current.mutateAsync({
        graphId: "g-1",
        cellId: "c-1",
        value: "hello",
      });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["agent-playground", "graph-dataset", "g-1"],
    });
    expect(callerOnSuccess).toHaveBeenCalledWith(
      response,
      { graphId: "g-1", cellId: "c-1", value: "hello" },
      undefined,
    );
  });

  it("useSaveDraftVersion and useCreateVersion keep meta.errorHandled when custom meta is passed", async () => {
    axios.put.mockResolvedValue({ data: { status: true } });
    axios.post.mockResolvedValue({ data: { status: true } });
    const { client, wrapper } = createHarness();
    const saveSuccess = vi.fn();
    const createSuccess = vi.fn();

    const { result: saveHook } = renderHook(
      () =>
        useSaveDraftVersion({
          onSuccess: saveSuccess,
          meta: { source: "dialog" },
        }),
      { wrapper },
    );
    const { result: createHook } = renderHook(
      () =>
        useCreateVersion({
          onSuccess: createSuccess,
          meta: { source: "builder" },
        }),
      { wrapper },
    );

    await act(async () => {
      await saveHook.current.mutateAsync({
        graphId: "g-1",
        versionId: "v-1",
        payload: {},
      });
      await createHook.current.mutateAsync({ graphId: "g-1", payload: {} });
    });

    const mutations = client.getMutationCache().getAll();
    expect(mutations).toHaveLength(2);
    expect(mutations[0].options.meta).toEqual({
      errorHandled: true,
      source: "dialog",
    });
    expect(mutations[1].options.meta).toEqual({
      errorHandled: true,
      source: "builder",
    });
    expect(saveSuccess).toHaveBeenCalledTimes(1);
    expect(createSuccess).toHaveBeenCalledTimes(1);
  });
});
