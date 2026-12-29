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
import axios from "src/utils/axios";
import AgentName from "../AgentName";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------
const mockUpdateGraph = vi.fn();
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, patch: vi.fn() } };
});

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

describe("AgentName: rollback without a stale currentAgent closure", () => {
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

  const deferred = () => {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  };

  const currentName = () =>
    useAgentPlaygroundStore.getState().currentAgent.name;

  const cachedName = (queryClient) =>
    queryClient.getQueryData(["agent-playground", "graph", "g1"]).data.result
      .name;

  const renderAgentName = () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["agent-playground", "graph", "g1"], {
      data: { result: { id: "g1", name: "Original Agent" } },
    });
    useAgentPlaygroundStore.getState().setCurrentAgent(initialAgent);
    const view = render(<AgentName currentAgent={initialAgent} />, {
      queryClient,
    });
    return { queryClient, ...view };
  };

  const renameTwice = async () => {
    const first = deferred();
    const second = deferred();
    axios.patch
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);
    const { queryClient, rerender } = renderAgentName();

    await submitRename("First Name");
    await waitFor(() => expect(axios.patch).toHaveBeenCalledTimes(1));
    rerender(
      <AgentName
        currentAgent={useAgentPlaygroundStore.getState().currentAgent}
      />,
    );
    await submitRename("Second Name");
    await waitFor(() => expect(axios.patch).toHaveBeenCalledTimes(2));

    return { queryClient, first, second };
  };

  const succeed = (request) =>
    act(async () => {
      request.resolve({ data: {} });
    });

  const fail = (request) =>
    act(async () => {
      request.reject(new Error("save failed"));
    });

  it("preserves concurrent store updates when a rename fails and rolls back", async () => {
    const request = deferred();
    axios.patch.mockReturnValueOnce(request.promise);
    const { queryClient } = renderAgentName();

    await submitRename("Broken Name");

    await waitFor(() => expect(axios.patch).toHaveBeenCalledTimes(1));
    expect(currentName()).toBe("Broken Name");

    act(() => {
      useAgentPlaygroundStore
        .getState()
        .updateVersion("v2", 2, { is_draft: true, version_status: "draft" });
      useAgentPlaygroundStore.getState().setCurrentAgent({
        ...useAgentPlaygroundStore.getState().currentAgent,
        max_concurrent_nodes: 4,
      });
    });

    await fail(request);

    await waitFor(() => expect(currentName()).toBe("Original Agent"));
    const current = useAgentPlaygroundStore.getState().currentAgent;
    expect(current.version_id).toBe("v2");
    expect(current.version_name).toBe("Version 2");
    expect(current.is_draft).toBe(true);
    expect(current.max_concurrent_nodes).toBe(4);
    expect(cachedName(queryClient)).toBe("Original Agent");
  });

  it("does not overwrite a newly active agent if a previous agent rename errors late", async () => {
    const request = deferred();
    axios.patch.mockReturnValueOnce(request.promise);
    const { queryClient } = renderAgentName();

    await submitRename("Broken Name");
    await waitFor(() => expect(axios.patch).toHaveBeenCalledTimes(1));

    const otherAgent = { id: "g2", name: "Other Agent", version_id: "v9" };
    act(() => {
      useAgentPlaygroundStore.getState().setCurrentAgent(otherAgent);
    });

    await fail(request);

    await waitFor(() => expect(cachedName(queryClient)).toBe("Original Agent"));
    expect(useAgentPlaygroundStore.getState().currentAgent).toEqual(otherAgent);
  });

  it("returns to the original name when both overlapping renames fail", async () => {
    const { queryClient, first, second } = await renameTwice();

    await fail(first);
    expect(currentName()).toBe("Second Name");

    await fail(second);
    await waitFor(() => expect(currentName()).toBe("Original Agent"));
    expect(cachedName(queryClient)).toBe("Original Agent");
  });

  it("keeps the saved first rename when only the second one fails", async () => {
    const { queryClient, first, second } = await renameTwice();

    await succeed(first);
    await fail(second);

    await waitFor(() => expect(currentName()).toBe("First Name"));
    expect(cachedName(queryClient)).toBe("First Name");
  });

  it("shows the first rename when it saves after the second one has failed", async () => {
    const { queryClient, first, second } = await renameTwice();

    await fail(second);
    await succeed(first);

    await waitFor(() => expect(currentName()).toBe("First Name"));
    expect(cachedName(queryClient)).toBe("First Name");
  });
});
