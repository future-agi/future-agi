import { describe, it, expect, beforeEach } from "vitest";
import { keepEdgesWithLivePorts, mapApiPort, portLabel } from "../ports";
import { useAgentPlaygroundStore } from "../../store";
import { outputPort } from "./fixtures";

const inputPort = { id: "in", display_name: "in", direction: "input" };

describe("ports", () => {
  it("labels a port from presentation.port_label, else display_name", () => {
    const port = outputPort("if", { metadata: { branch_label: "Is VIP" } });
    expect(portLabel(port, "metadata.branch_label")).toBe("Is VIP");
    expect(portLabel(port, "metadata.missing")).toBe("if");
    expect(portLabel(port, null)).toBe("if");
    expect(
      portLabel(outputPort("x", { metadata: { n: 2 } }), "metadata.n"),
    ).toBe("2");
    expect(
      portLabel(
        outputPort("x", { metadata: { html: { a: 1 } } }),
        "metadata.html",
      ),
    ).toBe("x");
    expect(portLabel(outputPort("x"), "__proto__.polluted")).toBe("x");
    expect(portLabel(undefined, "a")).toBe("");
  });

  it("maps API ports from the contract's snake_case fields only", () => {
    expect(
      mapApiPort({
        id: "p",
        key: "k",
        display_name: "a",
        direction: "output",
        data_schema: { type: "string" },
        ref_port_id: "r",
      }),
    ).toEqual({
      id: "p",
      key: "k",
      display_name: "a",
      direction: "output",
      data_schema: { type: "string" },
      required: undefined,
      ref_port_id: "r",
    });
    const camel = mapApiPort({
      id: "p",
      displayName: "a",
      dataSchema: { type: "string" },
      refPortId: "r",
    });
    expect(camel.display_name).toBeUndefined();
    expect(camel.data_schema).toEqual({});
    expect(camel).not.toHaveProperty("ref_port_id");
  });

  it("keeps metadata when mapping API ports", () => {
    expect(
      mapApiPort({ id: "p", display_name: "a", direction: "output" }),
    ).not.toHaveProperty("metadata");
    expect(
      mapApiPort({ id: "p", display_name: "a", metadata: { k: 1 } }).metadata,
    ).toEqual({ k: 1 });
  });

  it("drops only edges from a removed port of that node", () => {
    const edges = [
      { id: "a", source: "n1", target: "n2", sourceHandle: "port:if" },
      { id: "b", source: "n1", target: "n3", sourceHandle: "port:else" },
      { id: "c", source: "n1", target: "n4" },
      { id: "d", source: "n9", target: "n1", sourceHandle: "port:else" },
    ];
    const kept = keepEdgesWithLivePorts(edges, "n1", [
      inputPort,
      outputPort("if"),
    ]);
    expect(kept.map((e) => e.id)).toEqual(["a", "c", "d"]);
  });
});

describe("store: server-derived ports", () => {
  beforeEach(() => {
    useAgentPlaygroundStore.setState({
      nodes: [
        {
          id: "n1",
          type: "router",
          position: { x: 0, y: 0 },
          data: {
            label: "branch",
            ports: [outputPort("if"), outputPort("else")],
          },
        },
        {
          id: "n2",
          type: "llm_prompt",
          position: { x: 300, y: 0 },
          data: { label: "ask", ports: [outputPort("response")] },
        },
      ],
      edges: [
        { id: "e1", source: "n1", target: "n2", sourceHandle: "port:if" },
        { id: "e2", source: "n1", target: "n2", sourceHandle: "port:else" },
      ],
    });
  });

  it("replaceNodePorts swaps ports and drops edges of removed ports", () => {
    useAgentPlaygroundStore
      .getState()
      .replaceNodePorts("n1", [outputPort("if"), outputPort("vip")]);
    const { nodes, edges } = useAgentPlaygroundStore.getState();
    expect(nodes[0].data.ports.map((p) => p.display_name)).toEqual([
      "if",
      "vip",
    ]);
    expect(edges.map((e) => e.id)).toEqual(["e1"]);
  });

  it("replaceNodePorts ignores unknown nodes and non-arrays", () => {
    const before = useAgentPlaygroundStore.getState();
    before.replaceNodePorts("missing", []);
    before.replaceNodePorts("n1", null);
    const after = useAgentPlaygroundStore.getState();
    expect(after.nodes).toBe(before.nodes);
    expect(after.edges).toBe(before.edges);
  });

  it("syncGenericPortsFromResponse hydrates generic nodes only", () => {
    useAgentPlaygroundStore.getState().syncGenericPortsFromResponse([
      {
        id: "n1",
        ports: [{ id: "x", display_name: "if", direction: "output" }],
      },
      { id: "n2", ports: [] },
      { id: "unknown", ports: [] },
    ]);
    const { nodes, edges } = useAgentPlaygroundStore.getState();
    expect(nodes[0].data.ports).toEqual([
      expect.objectContaining({ id: "x", display_name: "if" }),
    ]);
    expect(nodes[1].data.ports.map((p) => p.display_name)).toEqual([
      "response",
    ]);
    expect(edges.map((e) => e.id)).toEqual(["e1"]);
    useAgentPlaygroundStore.getState().syncGenericPortsFromResponse(null);
  });

  it("syncGenericPortsFromResponse hydrates the conditional override", () => {
    useAgentPlaygroundStore.setState((state) => ({
      nodes: state.nodes.map((n) =>
        n.id === "n1" ? { ...n, type: "conditional" } : n,
      ),
    }));
    useAgentPlaygroundStore.getState().syncGenericPortsFromResponse([
      {
        id: "n1",
        ports: [
          { id: "y", display_name: "vip", direction: "output" },
          { id: "z", display_name: "else", direction: "output" },
        ],
      },
    ]);
    const { nodes } = useAgentPlaygroundStore.getState();
    expect(nodes[0].data.ports.map((p) => p.display_name)).toEqual([
      "vip",
      "else",
    ]);
  });

  it("keeps per-port source handles on connect, drops plain ones", () => {
    const { onConnect } = useAgentPlaygroundStore.getState();
    useAgentPlaygroundStore.setState({ edges: [] });
    onConnect({ source: "n1", target: "n2", sourceHandle: "port:if" });
    onConnect({ source: "n2", target: "n1", sourceHandle: "response" });
    const { edges } = useAgentPlaygroundStore.getState();
    expect(edges[0].sourceHandle).toBe("port:if");
    expect(edges[1]).not.toHaveProperty("sourceHandle");
  });

  it("matches backend ids by source port", () => {
    useAgentPlaygroundStore.getState().syncEdgeIdsFromResponse([
      {
        id: "b-else",
        source_node_id: "n1",
        target_node_id: "n2",
        source_port_name: "else",
      },
      {
        id: "b-if",
        source_node_id: "n1",
        target_node_id: "n2",
        source_port_name: "if",
      },
    ]);
    const { edges } = useAgentPlaygroundStore.getState();
    expect(edges.map((e) => e.id)).toEqual(["b-if", "b-else"]);
  });

  it("creates generic nodes with config and no fake response port", () => {
    const computed = useAgentPlaygroundStore
      .getState()
      .computeNewNodeData("web_fetch", { x: 5, y: 5 }, "n2", "tpl-http", "", {
        method: "GET",
      });
    expect(computed.ports).toBeUndefined();
    expect(computed.newNode).toMatchObject({
      type: "web_fetch",
      position: { x: 5, y: 5 },
      data: { node_template_id: "tpl-http", config: { method: "GET" } },
    });
    expect(computed.newNode.data).not.toHaveProperty("ports");
    expect(computed.newEdge).toMatchObject({ source: "n2" });
    const noSource = useAgentPlaygroundStore
      .getState()
      .computeNewNodeData("web_fetch", undefined, null, null, "", null);
    expect(noSource.newEdge).toBeNull();
    expect(noSource.newNode.data.config).toEqual({});
  });
});
