import { describe, it, expect } from "vitest";
import {
  buildGenericCreateFields,
  buildGenericPatchPayload,
  buildGenericSnapshotFields,
  connectionPortFields,
  edgeHandleFromConnection,
  parseGenericNodeData,
  portsFromNodeResponse,
} from "../payloads";
import {
  buildVersionPayload,
  parseVersionResponse,
} from "../../utils/versionPayloadUtils";
import {
  portHandleId,
  portNameFromHandle,
  UNKNOWN_NODE_TYPE,
} from "../constants";
import { NODE_KINDS, resolveNodeType } from "../registry";

const httpNode = {
  id: "n1",
  type: "web_fetch",
  position: { x: 1, y: 2 },
  data: {
    label: "Fetch",
    node_template_id: "tpl-http",
    config: { method: "GET", url: "https://api.test" },
    ports: [{ id: "p1", display_name: "body", direction: "output" }],
  },
};

describe("generic payloads", () => {
  it("snapshots template id and config, never ports or prompt_template", () => {
    expect(buildGenericSnapshotFields(httpNode)).toEqual({
      node_template_id: "tpl-http",
      config: { method: "GET", url: "https://api.test" },
    });
    expect(buildGenericSnapshotFields({ data: { config: ["bad"] } })).toEqual({
      node_template_id: null,
      config: {},
    });
  });

  it("builds create and PATCH bodies", () => {
    expect(buildGenericCreateFields({ a: 1 })).toEqual({ config: { a: 1 } });
    expect(buildGenericCreateFields(undefined)).toEqual({ config: {} });
    expect(
      buildGenericPatchPayload({ label: "Fetch", config: { url: "x" } }),
    ).toEqual({ name: "Fetch", config: { url: "x" } });
    expect(buildGenericPatchPayload({ config: null })).toEqual({ config: {} });
  });

  it("parses a generic API node", () => {
    expect(
      parseGenericNodeData({
        node_template_id: "tpl-http",
        config: { url: "x" },
        ports: [
          {
            id: "p",
            key: "body",
            display_name: "body",
            direction: "output",
            metadata: { branch_label: "If" },
          },
        ],
      }),
    ).toEqual({
      node_template_id: "tpl-http",
      config: { url: "x" },
      ports: [
        {
          id: "p",
          key: "body",
          display_name: "body",
          direction: "output",
          data_schema: {},
          required: undefined,
          metadata: { branch_label: "If" },
        },
      ],
    });
    expect(parseGenericNodeData({ config: [] }).config).toEqual({});
  });

  it("reads ports from a node response", () => {
    expect(portsFromNodeResponse({ ports: [] })).toEqual([]);
    expect(portsFromNodeResponse({})).toBeNull();
    expect(portsFromNodeResponse(null)).toBeNull();
    expect(
      portsFromNodeResponse({
        ports: [{ id: "p", display_name: "out", direction: "output" }],
      })[0].display_name,
    ).toBe("out");
  });

  it("maps per-port handles to source_port_name and back", () => {
    expect(portHandleId("else")).toBe("port:else");
    expect(portNameFromHandle("port:else")).toBe("else");
    expect(portNameFromHandle("output")).toBeNull();
    expect(portNameFromHandle(undefined)).toBeNull();
    expect(connectionPortFields("port:if")).toEqual({
      source_port_name: "if",
    });
    expect(connectionPortFields("output")).toEqual({});
    expect(connectionPortFields(null)).toEqual({});
    expect(edgeHandleFromConnection({ source_port_name: "if" })).toEqual({
      sourceHandle: "port:if",
    });
    expect(edgeHandleFromConnection({ sourcePortName: "else" })).toEqual({
      sourceHandle: "port:else",
    });
    expect(edgeHandleFromConnection({})).toEqual({});
  });
});

describe("version payloads with generic nodes", () => {
  it("sends config for generic nodes and prompt_template only for llm_prompt", () => {
    const llmNode = {
      id: "n0",
      type: "llm_prompt",
      position: { x: 0, y: 0 },
      data: { label: "Ask", node_template_id: "tpl-llm", config: {} },
    };
    const payload = buildVersionPayload(
      [llmNode, httpNode],
      [
        { id: "e1", source: "n0", target: "n1" },
        { id: "e2", source: "n1", target: "n0", sourceHandle: "port:body" },
      ],
    );
    const [llm, http] = payload.nodes;
    expect(llm).toHaveProperty("prompt_template");
    expect(llm).not.toHaveProperty("config");
    expect(http).toEqual({
      id: "n1",
      type: "atomic",
      name: "Fetch",
      position: { x: 1, y: 2 },
      node_template_id: "tpl-http",
      config: { method: "GET", url: "https://api.test" },
    });
    expect(payload.node_connections).toEqual([
      { source_node_id: "n0", target_node_id: "n1" },
      { source_node_id: "n1", target_node_id: "n0", source_port_name: "body" },
    ]);
  });

  it("round-trips node type and sourceHandle through the API shape", () => {
    const { nodes, edges } = parseVersionResponse({
      nodes: [
        {
          id: "n1",
          type: "atomic",
          name: "Branch",
          node_template_name: "conditional",
          node_template_id: "tpl-cond",
          config: { branches: [] },
          ports: [{ id: "p", display_name: "if", direction: "output" }],
        },
        {
          id: "n2",
          type: "atomic",
          name: "Ask",
          node_template_name: "llm_prompt",
          prompt_template: {},
        },
        {
          id: "n3",
          type: "atomic",
          name: "Gone",
          node_template_name: "removed_template",
        },
      ],
      node_connections: [
        {
          id: "c1",
          source_node_id: "n1",
          target_node_id: "n2",
          source_port_name: "if",
        },
        { id: "c2", source_node_id: "n2", target_node_id: "n3" },
      ],
    });
    expect(nodes.map((n) => n.type)).toEqual([
      "conditional",
      "llm_prompt",
      "removed_template",
    ]);
    expect(nodes[0].data).toMatchObject({
      label: "Branch",
      node_template_id: "tpl-cond",
      config: { branches: [] },
    });
    expect(nodes[0].data).not.toHaveProperty("_initialConfig");
    expect(edges[0]).toEqual({
      id: "c1",
      source: "n1",
      target: "n2",
      sourceHandle: "port:if",
    });
    expect(edges[1]).not.toHaveProperty("sourceHandle");

    const again = buildVersionPayload(nodes, edges);
    expect(again.node_connections[0].source_port_name).toBe("if");
    expect(again.nodes[0]).toMatchObject({
      node_template_id: "tpl-cond",
      config: { branches: [] },
    });
    expect(again.nodes[0]).not.toHaveProperty("prompt_template");
  });

  it("parses an atomic node without a template name as unavailable, not llm_prompt", () => {
    const { nodes } = parseVersionResponse({
      nodes: [
        { id: "n1", type: "atomic", name: "Orphan", config: {}, ports: [] },
        { id: "n2", type: "subgraph", name: "Sub", ports: [] },
      ],
      node_connections: [],
    });
    expect(nodes.map((n) => n.type)).toEqual([UNKNOWN_NODE_TYPE, "agent"]);
    expect(nodes[0].data).not.toHaveProperty("prompt_template_id");
    const entry = resolveNodeType({ byName: {}, loaded: true }, nodes[0].type);
    expect(entry.kind).toBe(NODE_KINDS.UNAVAILABLE);
  });
});

describe("http_request payloads", () => {
  it("send config like a generic node and add the output ports to snapshots", async () => {
    const { httpRequestPayloads } = await import(
      "../overrides/httpRequestPayloads"
    );
    const generic = await import("../payloads");
    const config = { method: "POST", url: "https://x.example" };
    expect(httpRequestPayloads.buildCreateFields(config)).toEqual(
      generic.buildGenericCreateFields(config),
    );
    expect(
      httpRequestPayloads.buildPatchPayload({ label: "Fetch", config }),
    ).toEqual({ name: "Fetch", config });

    const node = {
      data: {
        node_template_id: "tpl-http",
        config,
        ports: [
          { id: "in", key: "custom", display_name: "q", direction: "input" },
          {
            id: "out",
            key: "response",
            display_name: "response",
            direction: "output",
            data_schema: { type: "object" },
          },
        ],
      },
    };
    expect(httpRequestPayloads.buildSnapshotFields(node)).toEqual({
      ...generic.buildGenericSnapshotFields(node),
      ports: [
        {
          id: "out",
          key: "response",
          display_name: "response",
          direction: "output",
          data_schema: { type: "object" },
        },
      ],
    });
  });
});
