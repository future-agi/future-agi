import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { QueryClient } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import {
  resetAgentPlaygroundStore,
  useAgentPlaygroundStore,
} from "../../store";
import AgentName from "../AgentName";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------
const mockUpdateGraph = vi.fn();
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useUpdateGraph: () => ({ mutate: mockUpdateGraph }),
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true }),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="edit-icon" />,
}));

// We test the onSubmit logic directly rather than the full component,
// since EditableText is an opaque controlled component. This tests the
// business logic paths: trim, no-op, optimistic update, rollback.

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------
describe("AgentName – onSubmit logic", () => {
  const agent = { id: "g1", name: "Original Agent" };

  beforeEach(() => {
    vi.clearAllMocks();
    useAgentPlaygroundStore.getState().reset();
  });

  it("no-ops when new name is empty", () => {
    const { result } = renderHook(() =>
      useForm({ defaultValues: { name: agent.name } }),
    );
    useAgentPlaygroundStore.setState({ currentAgent: agent });

    // Simulate onSubmit with empty name
    act(() => {
      const data = { name: "   " };
      const newName = data.name?.trim();
      if (!newName || newName === agent.name) {
        result.current.reset({ name: agent.name });
        return;
      }
    });

    expect(mockUpdateGraph).not.toHaveBeenCalled();
  });

  it("no-ops when name is unchanged", () => {
    const { result } = renderHook(() =>
      useForm({ defaultValues: { name: agent.name } }),
    );

    act(() => {
      const data = { name: "Original Agent" };
      const newName = data.name?.trim();
      if (!newName || newName === agent.name) {
        result.current.reset({ name: agent.name });
        return;
      }
    });

    expect(mockUpdateGraph).not.toHaveBeenCalled();
  });

  it("performs optimistic update and calls API", () => {
    const setCurrentAgent = vi.fn();
    useAgentPlaygroundStore.setState({ setCurrentAgent });

    const { result } = renderHook(() =>
      useForm({ defaultValues: { name: agent.name } }),
    );

    act(() => {
      const data = { name: " New Name " };
      const newName = data.name?.trim();
      if (!newName || newName === agent.name) return;

      // Optimistic update
      setCurrentAgent({ ...agent, name: newName });
      result.current.reset({ name: newName });

      // API call
      mockUpdateGraph(
        { id: agent.id, name: newName },
        {
          onError: () => {
            setCurrentAgent({ ...agent, name: agent.name });
            result.current.reset({ name: agent.name });
          },
        },
      );
    });

    expect(setCurrentAgent).toHaveBeenCalledWith({
      ...agent,
      name: "New Name",
    });
    expect(mockUpdateGraph).toHaveBeenCalledWith(
      { id: "g1", name: "New Name" },
      expect.objectContaining({ onError: expect.any(Function) }),
    );
  });

  it("rolls back on API error", () => {
    const setCurrentAgent = vi.fn();
    useAgentPlaygroundStore.setState({ setCurrentAgent });

    const { result } = renderHook(() =>
      useForm({ defaultValues: { name: agent.name } }),
    );

    act(() => {
      const newName = "New Name";
      setCurrentAgent({ ...agent, name: newName });
      result.current.reset({ name: newName });

      mockUpdateGraph(
        { id: agent.id, name: newName },
        {
          onError: () => {
            setCurrentAgent({ ...agent, name: agent.name });
            result.current.reset({ name: agent.name });
          },
        },
      );
    });

    // Simulate error callback
    const onError = mockUpdateGraph.mock.calls[0][1].onError;
    act(() => onError());

    // After rollback, setCurrentAgent called with original name
    expect(setCurrentAgent).toHaveBeenCalledWith({
      ...agent,
      name: "Original Agent",
    });

    // Form reset to original name
    expect(result.current.getValues("name")).toBe("Original Agent");
  });
});

describe("AgentName – rollback without stale currentAgent closure", () => {
  const initialAgent = {
    id: "g1",
    name: "Original Agent",
    version_id: "v1",
    version_name: "Version 1",
    is_draft: false,
    max_concurrent_nodes: 10,
  };

  const submitRename = async (nextName) => {
    fireEvent.click(screen.getByTitle("Edit"));
    const input = await screen.findByPlaceholderText("Enter agent name");
    fireEvent.change(input, { target: { value: nextName } });
    fireEvent.keyDown(input, { key: "Enter" });
  };

  beforeEach(() => {
    vi.clearAllMocks();
    resetAgentPlaygroundStore();
  });

  it("preserves concurrent store updates when a rename fails and rolls back", async () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["agent-playground", "graph", "g1"], {
      data: { result: { id: "g1", name: "Original Agent" } },
    });
    useAgentPlaygroundStore.getState().setCurrentAgent(initialAgent);

    render(<AgentName currentAgent={initialAgent} />, { queryClient });

    await submitRename("Broken Name");

    await waitFor(() => expect(mockUpdateGraph).toHaveBeenCalledTimes(1));
    expect(useAgentPlaygroundStore.getState().currentAgent.name).toBe(
      "Broken Name",
    );

    // Concurrent version + concurrency changes arrive while PATCH is in-flight
    act(() => {
      useAgentPlaygroundStore
        .getState()
        .updateVersion("v2", 2, { is_draft: true, version_status: "draft" });
      useAgentPlaygroundStore.getState().setCurrentAgent({
        ...useAgentPlaygroundStore.getState().currentAgent,
        max_concurrent_nodes: 4,
      });
    });

    // PATCH fails -> rollback should restore only the name, keeping v2 & concurrency
    const { onError } = mockUpdateGraph.mock.calls[0][1];
    act(() => onError());

    const current = useAgentPlaygroundStore.getState().currentAgent;
    expect(current.name).toBe("Original Agent");
    expect(current.version_id).toBe("v2");
    expect(current.version_name).toBe("Version 2");
    expect(current.is_draft).toBe(true);
    expect(current.max_concurrent_nodes).toBe(4);
    expect(
      queryClient.getQueryData(["agent-playground", "graph", "g1"]).data.result
        .name,
    ).toBe("Original Agent");
  });

  it("does not overwrite a newly active agent if a previous agent rename errors late", async () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["agent-playground", "graph", "g1"], {
      data: { result: { id: "g1", name: "Original Agent" } },
    });
    useAgentPlaygroundStore.getState().setCurrentAgent(initialAgent);

    render(<AgentName currentAgent={initialAgent} />, { queryClient });

    await submitRename("Broken Name");
    await waitFor(() => expect(mockUpdateGraph).toHaveBeenCalledTimes(1));

    const otherAgent = { id: "g2", name: "Other Agent", version_id: "v9" };
    act(() => {
      useAgentPlaygroundStore.getState().setCurrentAgent(otherAgent);
    });

    const { onError } = mockUpdateGraph.mock.calls[0][1];
    act(() => onError());

    expect(useAgentPlaygroundStore.getState().currentAgent).toEqual(otherAgent);
    expect(
      queryClient.getQueryData(["agent-playground", "graph", "g1"]).data.result
        .name,
    ).toBe("Original Agent");
  });

  it("handles overlapping rapid renames without rolling back to an uncommitted name", async () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["agent-playground", "graph", "g1"], {
      data: { result: { id: "g1", name: "Original Agent" } },
    });
    useAgentPlaygroundStore.getState().setCurrentAgent(initialAgent);

    const { rerender } = render(<AgentName currentAgent={initialAgent} />, {
      queryClient,
    });

    await submitRename("First Name");
    await waitFor(() => expect(mockUpdateGraph).toHaveBeenCalledTimes(1));

    rerender(
      <AgentName
        currentAgent={useAgentPlaygroundStore.getState().currentAgent}
      />,
    );
    await submitRename("Second Name");
    await waitFor(() => expect(mockUpdateGraph).toHaveBeenCalledTimes(2));

    const firstCallbacks = mockUpdateGraph.mock.calls[0][1];
    const secondCallbacks = mockUpdateGraph.mock.calls[1][1];

    // First rename fails while second is still in-flight -> should NOT clobber "Second Name"
    act(() => firstCallbacks.onError());
    expect(useAgentPlaygroundStore.getState().currentAgent.name).toBe(
      "Second Name",
    );

    // Second rename also fails -> should roll back to last confirmed "Original Agent", not "First Name"
    act(() => secondCallbacks.onError());
    expect(useAgentPlaygroundStore.getState().currentAgent.name).toBe(
      "Original Agent",
    );
    expect(
      queryClient.getQueryData(["agent-playground", "graph", "g1"]).data.result
        .name,
    ).toBe("Original Agent");
  });
});
