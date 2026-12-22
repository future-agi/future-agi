import { describe, it, expect } from "vitest";
import {
  buildVersionPayload,
  parseVersionResponse,
} from "../versionPayloadUtils";
import { API_NODE_TYPES, NODE_TYPES } from "../constants";

function createApiConditionalNode(overrides = {}) {
  return {
    id: "cond-1",
    type: API_NODE_TYPES.ATOMIC,
    name: "route_ticket",
    node_template_id: "tpl-conditional",
    node_template_name: "conditional",
    position: { x: 100, y: 200 },
    config: {
      branches: [
        {
          id: "if",
          label: "High priority",
          logical_operator: "and",
          conditions: [
            { left: "{{triage.priority}}", operator: "==", right: "high" },
          ],
        },
      ],
    },
    ports: [
      {
        id: "port-in-1",
        key: "custom",
        display_name: "triage.priority",
        direction: "input",
        data_schema: {},
        required: false,
      },
      {
        id: "port-out-if",
        key: "custom",
        display_name: "if",
        direction: "output",
        data_schema: { type: "object" },
        metadata: { branch_label: "High priority", branch_index: 0 },
        required: false,
      },
      {
        id: "port-out-else",
        key: "custom",
        display_name: "else",
        direction: "output",
        data_schema: { type: "object" },
        metadata: { branch_label: "Else", branch_index: 1 },
        required: false,
      },
    ],
    ...overrides,
  };
}

describe("parseVersionResponse — conditional nodes", () => {
  it("maps atomic nodes with node_template_name conditional to CONDITIONAL type", () => {
    const { nodes } = parseVersionResponse({
      nodes: [createApiConditionalNode()],
    });
    expect(nodes[0].type).toBe(NODE_TYPES.CONDITIONAL);
  });

  it("carries config, template ids, and branch port metadata", () => {
    const { nodes } = parseVersionResponse({
      nodes: [createApiConditionalNode()],
    });
    expect(nodes[0].data.node_template_id).toBe("tpl-conditional");
    expect(nodes[0].data.node_template_name).toBe("conditional");
    expect(nodes[0].data.config.branches).toHaveLength(1);
    expect(nodes[0].data.config.branches[0].id).toBe("if");

    const outputPorts = nodes[0].data.ports.filter(
      (p) => p.direction === "output",
    );
    expect(outputPorts).toHaveLength(2);
    expect(outputPorts[0].metadata).toEqual({
      branch_label: "High priority",
      branch_index: 0,
    });
    expect(outputPorts[1].metadata).toEqual({
      branch_label: "Else",
      branch_index: 1,
    });
  });

  it("accepts camelCase nodeTemplateName", () => {
    const apiNode = createApiConditionalNode();
    apiNode.nodeTemplateName = "conditional";
    delete apiNode.node_template_name;
    const { nodes } = parseVersionResponse({ nodes: [apiNode] });
    expect(nodes[0].type).toBe(NODE_TYPES.CONDITIONAL);
  });
});

describe("buildVersionPayload — conditional nodes", () => {
  const conditionalConfig = {
    branches: [
      {
        id: "if",
        label: "If",
        logical_operator: "and",
        conditions: [{ left: "{{a.score}}", operator: ">", right: "5" }],
      },
    ],
  };

  function storeConditionalNode() {
    return {
      id: "cond-1",
      type: NODE_TYPES.CONDITIONAL,
      position: { x: 10, y: 20 },
      data: {
        label: "route_ticket",
        node_template_id: "tpl-conditional",
        config: conditionalConfig,
        ports: [
          {
            id: "port-out-if",
            key: "custom",
            display_name: "if",
            direction: "output",
            data_schema: { type: "object" },
          },
          {
            id: "port-out-else",
            key: "custom",
            display_name: "else",
            direction: "output",
            data_schema: { type: "object" },
          },
        ],
      },
    };
  }

  it("sends config without prompt_template and preserves branch output ports", () => {
    const payload = buildVersionPayload([storeConditionalNode()], []);
    const [apiNode] = payload.nodes;
    expect(apiNode.type).toBe(API_NODE_TYPES.ATOMIC);
    expect(apiNode.node_template_id).toBe("tpl-conditional");
    expect(apiNode.config).toEqual(conditionalConfig);
    expect(apiNode.prompt_template).toBeUndefined();
    expect(apiNode.ports.map((p) => p.display_name)).toEqual(["if", "else"]);
  });

  it("round-trips conditional config through parseVersionResponse", () => {
    const payload = buildVersionPayload([storeConditionalNode()], []);
    const parsed = parseVersionResponse({
      nodes: [
        {
          ...payload.nodes[0],
          node_template_name: "conditional",
          ports: [],
        },
      ],
      node_connections: [],
    });
    expect(parsed.nodes[0].type).toBe(NODE_TYPES.CONDITIONAL);
    expect(parsed.nodes[0].data.config).toEqual(conditionalConfig);
  });
});
