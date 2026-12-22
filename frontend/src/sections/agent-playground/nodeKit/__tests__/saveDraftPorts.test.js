import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import useSaveDraft from "../../AgentBuilder/hooks/useSaveDraft";
import { useAgentPlaygroundStore } from "../../store";
import { outputPort } from "./fixtures";

const mockCreateVersionMutation = vi.fn();
vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canEditAgent: true, isReadOnly: false }),
}));
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useSaveDraftVersion: () => ({ mutate: vi.fn() }),
  useCreateVersion: () => ({ mutate: mockCreateVersionMutation }),
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn() },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers();
  useAgentPlaygroundStore.getState().reset();
});
afterEach(() => vi.useRealTimers());

describe("ensureDraft: create-version response", () => {
  it("applies server-derived ports and config to generic nodes and leaves override nodes", async () => {
    useAgentPlaygroundStore.setState({
      currentAgent: { id: "g1", version_id: "v1", is_draft: false },
      nodes: [
        {
          id: "branch",
          type: "conditional",
          position: { x: 0, y: 0 },
          data: {
            label: "route",
            config: { branches: [{ id: "if" }] },
            ports: [
              outputPort("if", { id: "old-if" }),
              outputPort("else", { id: "old-else" }),
            ],
          },
        },
        {
          id: "ask",
          type: "llm_prompt",
          position: { x: 300, y: 0 },
          data: { label: "ask", ports: [outputPort("response")] },
        },
      ],
      edges: [
        {
          id: "e1",
          source: "branch",
          target: "ask",
          sourceHandle: "port:else",
        },
      ],
    });
    const { result } = renderHook(() => useSaveDraft());
    let draft;
    await act(async () => {
      draft = result.current.ensureDraft();
    });
    // loadVersion is skipped for this response: ports come from it directly.
    await act(async () => {
      vi.advanceTimersByTime(200);
    });

    // The POST snapshot carries the remapped ids; the response echoes them.
    const { payload } = mockCreateVersionMutation.mock.calls[0][0];
    const [branchId, askId] = payload.nodes.map((n) => n.id);
    const { onSuccess } = mockCreateVersionMutation.mock.calls[0][1];
    await act(async () => {
      onSuccess({
        data: {
          result: {
            version_id: "v-new",
            nodes: [
              {
                id: branchId,
                // The server may fill config in (eval steps pin versions).
                config: { branches: [{ id: "if", label: "If" }] },
                ports: [outputPort("if", { id: "srv-if" })],
              },
              { id: askId, ports: [] },
            ],
          },
        },
      });
      await draft;
    });
    expect(useAgentPlaygroundStore.getState()._skipNextLoadVersion).toBe(true);

    const { nodes, edges } = useAgentPlaygroundStore.getState();
    expect(nodes.find((n) => n.id === branchId).data.ports).toEqual([
      expect.objectContaining({ id: "srv-if", display_name: "if" }),
    ]);
    expect(nodes.find((n) => n.id === branchId).data.config).toEqual({
      branches: [{ id: "if", label: "If" }],
    });
    expect(
      nodes.find((n) => n.id === askId).data.ports.map((p) => p.id),
    ).toEqual(["port-response"]);
    // The edge from the removed "else" port is dropped.
    expect(edges).toEqual([]);
  });
});
