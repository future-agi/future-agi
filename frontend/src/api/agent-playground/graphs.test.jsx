import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { mapGraphToAgent, useUpdateGraph } from "./graphs";
import { useAgentPlaygroundStore } from "src/sections/agent-playground/store/agent-playground-store";

const mockPatch = vi.fn();
vi.mock("src/utils/axios", () => ({
  default: { patch: (...args) => mockPatch(...args) },
  endpoints: { agentPlayground: { updateGraph: (id) => `/graphs/${id}/` } },
}));

const detailKey = ["agent-playground", "graph", "g1"];

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function setup(options) {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  queryClient.setQueryData(detailKey, {
    data: { result: { id: "g1", name: "Agent", max_concurrent_nodes: 10 } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const hook = renderHook(() => useUpdateGraph(options), { wrapper });
  return { ...hook, queryClient };
}

const agent = () => useAgentPlaygroundStore.getState().currentAgent;
const cached = (queryClient) => queryClient.getQueryData(detailKey).data.result;

describe("mapGraphToAgent", () => {
  it("carries the saved max parallel steps", () => {
    expect(
      mapGraphToAgent({
        id: "g1",
        name: "Agent",
        max_concurrent_nodes: 3,
        active_version: { id: "v1", version_number: 2, status: "active" },
      }),
    ).toMatchObject({
      id: "g1",
      version_id: "v1",
      max_concurrent_nodes: 3,
      is_draft: false,
    });
  });
});

describe("useUpdateGraph", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "g1", name: "Agent", max_concurrent_nodes: 10 },
    });
  });

  it("patches the open agent and the detail cache before the request ends", async () => {
    const req = deferred();
    mockPatch.mockReturnValue(req.promise);
    const { result, queryClient } = setup();

    act(() => result.current.mutate({ id: "g1", max_concurrent_nodes: 3 }));

    await waitFor(() => expect(agent().max_concurrent_nodes).toBe(3));
    expect(cached(queryClient).max_concurrent_nodes).toBe(3);
    expect(mockPatch).toHaveBeenCalledWith("/graphs/g1/", {
      max_concurrent_nodes: 3,
    });
    await act(async () => req.resolve({ data: {} }));
    expect(agent().max_concurrent_nodes).toBe(3);
  });

  it("restores only the saved fields on error and keeps other changes", async () => {
    const req = deferred();
    mockPatch.mockReturnValue(req.promise);
    const onError = vi.fn();
    const { result, queryClient } = setup({ onError });

    act(() => result.current.mutate({ id: "g1", max_concurrent_nodes: 51 }));
    await waitFor(() => expect(agent().max_concurrent_nodes).toBe(51));
    useAgentPlaygroundStore.setState({
      currentAgent: { ...agent(), name: "Renamed" },
    });

    await act(async () => req.reject({ statusCode: 400 }));

    await waitFor(() => expect(onError).toHaveBeenCalled());
    expect(agent()).toMatchObject({
      max_concurrent_nodes: 10,
      name: "Renamed",
    });
    expect(cached(queryClient).max_concurrent_nodes).toBe(10);
  });

  it("still rolls back after the caller unmounts", async () => {
    const req = deferred();
    mockPatch.mockReturnValue(req.promise);
    const onError = vi.fn();
    const { result, unmount } = setup({ onError });

    act(() => result.current.mutate({ id: "g1", max_concurrent_nodes: 0 }));
    await waitFor(() => expect(agent().max_concurrent_nodes).toBe(0));
    unmount();

    await act(async () => req.reject({ statusCode: 400 }));

    await waitFor(() => expect(agent().max_concurrent_nodes).toBe(10));
    expect(onError).toHaveBeenCalled();
  });

  it("never writes onto another agent opened meanwhile", async () => {
    const req = deferred();
    mockPatch.mockReturnValue(req.promise);
    const { result } = setup();

    act(() => result.current.mutate({ id: "g1", max_concurrent_nodes: 5 }));
    await waitFor(() => expect(agent().max_concurrent_nodes).toBe(5));
    const other = { id: "g2", name: "Other", max_concurrent_nodes: 7 };
    useAgentPlaygroundStore.setState({ currentAgent: other });

    await act(async () => req.reject({ statusCode: 400 }));

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(agent()).toEqual(other);
  });

  it("leaves the open agent alone when saving a different graph", async () => {
    mockPatch.mockResolvedValue({ data: {} });
    const { result } = setup();

    await act(async () =>
      result.current.mutateAsync({ id: "g9", name: "Elsewhere" }),
    );

    expect(agent()).toMatchObject({ id: "g1", name: "Agent" });
  });
});
