import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";
import useAddNodeOptimistic from "../../AgentBuilder/hooks/useAddNodeOptimistic";
import usePartialNodeUpdate from "../../AgentBuilder/hooks/usePartialNodeUpdate";
import { useAgentPlaygroundStore } from "../../store";
import { useNodeTemplateStore } from "../templateStore";
import { ALL_TEMPLATES } from "./fixtures";

const mockAddNodeApi = vi.fn();
const mockMutateAsync = vi.fn();
vi.mock("src/api/agent-playground/agent-playground", () => ({
  addNodeApi: (...args) => mockAddNodeApi(...args),
  useUpdateNode: () => ({ mutateAsync: mockMutateAsync, isPending: false }),
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn() },
}));
const mockEnqueueSnackbar = vi.fn();
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));
const mockEnsureDraft = vi.fn();
vi.mock("../../AgentBuilder/saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: mockEnsureDraft }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  mockEnsureDraft.mockResolvedValue(true);
  useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
  useAgentPlaygroundStore.setState({
    nodes: [
      {
        id: "src",
        type: "llm_prompt",
        position: { x: 0, y: 0 },
        data: { label: "ask", ports: [] },
      },
    ],
    edges: [],
    currentAgent: { id: "g1", version_id: "v1", is_draft: true },
  });
});

describe("generic node create", () => {
  it("posts default_config and no ports, then takes ports from the response", async () => {
    mockAddNodeApi.mockResolvedValue({
      id: "x",
      ports: [{ id: "p1", display_name: "body", direction: "output" }],
      node_connection: { id: "conn-1" },
    });
    const { result } = renderHook(() => useAddNodeOptimistic());
    let added;
    await act(async () => {
      added = await result.current.addNode({
        type: "web_fetch",
        position: { x: 10, y: 10 },
        sourceNodeId: "src",
        node_template_id: "tpl-http",
      });
    });
    const body = mockAddNodeApi.mock.calls[0][0].data;
    expect(body).toMatchObject({
      type: "atomic",
      node_template_id: "tpl-http",
      config: {
        method: "GET",
        url: "",
        headers: [],
        timeout_seconds: 30,
      },
    });
    expect(body).not.toHaveProperty("ports");
    expect(body).not.toHaveProperty("prompt_template");
    await waitFor(() =>
      expect(
        useAgentPlaygroundStore.getState().getNodeById(added.nodeId).data.ports,
      ).toEqual([expect.objectContaining({ display_name: "body" })]),
    );
  });

  it("surfaces the backend reason when create fails", async () => {
    // The axios interceptor rejects with the body plus statusCode.
    mockAddNodeApi.mockRejectedValue({
      result: "url: is required",
      statusCode: 400,
    });
    const { result } = renderHook(() => useAddNodeOptimistic());
    await act(async () => {
      await result.current.addNode({
        type: "web_fetch",
        position: { x: 10, y: 10 },
        node_template_id: "tpl-http",
        config: { method: "GET" },
      });
    });
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Failed to add node: url: is required",
        { variant: "error" },
      ),
    );
    expect(useAgentPlaygroundStore.getState().nodes).toHaveLength(1);
  });
});

describe("generic node PATCH", () => {
  it("sends {name, config} for generic nodes", async () => {
    useAgentPlaygroundStore.setState({
      nodes: [
        {
          id: "n1",
          type: "web_fetch",
          position: { x: 0, y: 0 },
          data: { label: "fetch", config: {} },
        },
      ],
    });
    mockMutateAsync.mockResolvedValue({ id: "n1" });
    const { result } = renderHook(() => usePartialNodeUpdate());
    await act(async () => {
      await result.current.partialUpdate("n1", {
        label: "fetch",
        config: { url: "x" },
      });
    });
    expect(mockMutateAsync).toHaveBeenCalledWith({
      graphId: "g1",
      versionId: "v1",
      nodeId: "n1",
      data: { name: "fetch", config: { url: "x" } },
    });
  });
});
