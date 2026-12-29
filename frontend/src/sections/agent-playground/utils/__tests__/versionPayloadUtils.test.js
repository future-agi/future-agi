import { describe, it, expect } from "vitest";
import {
  buildVersionPayload,
  parseVersionResponse,
  sanitizeNodePosition,
} from "../versionPayloadUtils";
import { calculateNodePosition } from "../../store/agent-playground-store";
import { createPromptNode, createAgentNode, createEdge } from "./fixtures";
import { API_NODE_TYPES, NODE_X_OFFSET, VERSION_STATUS } from "../constants";

// ---------------------------------------------------------------------------
// buildVersionPayload
// ---------------------------------------------------------------------------
describe("buildVersionPayload", () => {
  it("maps LLM_PROMPT nodes to ATOMIC type", () => {
    const nodes = [createPromptNode("p1")];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].type).toBe(API_NODE_TYPES.ATOMIC);
    expect(result.nodes[0].id).toBe("p1");
  });

  it("maps AGENT nodes to SUBGRAPH type with ref_graph_version_id", () => {
    const nodes = [createAgentNode("a1", { ref_graph_version_id: "v-42" })];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].type).toBe(API_NODE_TYPES.SUBGRAPH);
    expect(result.nodes[0].ref_graph_version_id).toBe("v-42");
  });

  it("uses default DRAFT status", () => {
    const result = buildVersionPayload([], []);
    expect(result.status).toBe(VERSION_STATUS.DRAFT);
  });

  it("accepts status override", () => {
    const result = buildVersionPayload([], [], { status: "active" });
    expect(result.status).toBe("active");
  });

  it("includes commit_message when provided", () => {
    const result = buildVersionPayload([], [], {
      commitMessage: "Initial commit",
    });
    expect(result.commit_message).toBe("Initial commit");
  });

  it("omits commit_message when not provided", () => {
    const result = buildVersionPayload([], []);
    expect(result).not.toHaveProperty("commit_message");
  });

  it("passes through output ports from node data", () => {
    const ports = [
      {
        temp_id: "p1-out",
        key: "response",
        display_name: "response",
        direction: "output",
        data_schema: { type: "string" },
        required: false,
      },
    ];
    const nodes = [
      {
        id: "p1",
        type: "llm_prompt",
        position: { x: 0, y: 0 },
        data: {
          label: "Prompt p1",
          node_template_id: "tpl-prompt",
          ports,
          config: {
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [],
          },
        },
      },
    ];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].ports).toHaveLength(1);
    expect(result.nodes[0].ports[0].key).toBe("response");
  });

  it("derives prompt output port schemas from the response format while serializing versions", () => {
    const responseSchema = {
      type: "object",
      properties: { answer: { type: "string" } },
    };
    const nodes = [
      {
        id: "p-json",
        type: "llm_prompt",
        position: { x: 0, y: 0 },
        data: {
          label: "Prompt json",
          node_template_id: "tpl-prompt",
          ports: [
            {
              temp_id: "p-json-out",
              key: "response",
              display_name: "response",
              direction: "output",
              data_schema: { type: "string" },
              required: true,
            },
          ],
          config: {
            outputFormat: "json",
            modelConfig: {
              model: "gpt-4o-mini",
              responseSchema,
            },
            messages: [],
          },
        },
      },
    ];

    const result = buildVersionPayload(nodes, []);

    // A JSON output format alone does not make the node return an object:
    // it runs as text, so the port stays a string and the engine gets "string".
    expect(result.nodes[0].ports[0].data_schema).toEqual({ type: "string" });
    expect(result.nodes[0].prompt_template.output_format).toBe("string");
  });

  it.each(["json", "json_object", "audio"])(
    "sends output_format string to the engine for an imported %s prompt",
    (outputFormat) => {
      const nodes = [
        {
          id: "p-fmt",
          type: "llm_prompt",
          position: { x: 0, y: 0 },
          data: {
            label: "Prompt fmt",
            node_template_id: "tpl-prompt",
            ports: [],
            config: {
              outputFormat,
              modelConfig: { model: "gpt-4o-mini", responseFormat: "json" },
              messages: [
                { role: "user", content: [{ type: "text", text: "Hi" }] },
              ],
              payload: {
                promptConfig: [
                  { configuration: { output_format: outputFormat } },
                ],
              },
            },
          },
        },
      ];

      const [apiNode] = buildVersionPayload(nodes, []).nodes;

      expect(apiNode.prompt_template.output_format).toBe("string");
      expect(apiNode.prompt_template.response_format).toBe("json");
    },
  );

  it("converts edges to node_connections with source_node_id/target_node_id", () => {
    const sourceNode = createPromptNode("s1");
    const targetNode = createPromptNode("t1");
    const edges = [createEdge("s1", "t1")];
    const result = buildVersionPayload([sourceNode, targetNode], edges);
    expect(result.node_connections).toHaveLength(1);
    expect(result.node_connections[0].source_node_id).toBe("s1");
    expect(result.node_connections[0].target_node_id).toBe("t1");
  });

  it("transforms config with model and messages for API", () => {
    const nodes = [createPromptNode("p1")];
    const result = buildVersionPayload(nodes, []);
    const pt = result.nodes[0].prompt_template;
    expect(pt.model).toBe("gpt-4");
    expect(pt.messages).toEqual([
      {
        id: "msg-0",
        role: "user",
        content: [{ type: "text", text: "Hello {{name}}" }],
      },
    ]);
  });

  it("includes node_template_id for atomic nodes", () => {
    const nodes = [createPromptNode("p1")];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].node_template_id).toBe("tpl-prompt");
  });

  it("does not include node_template_id for subgraph nodes", () => {
    const nodes = [createAgentNode("a1")];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0]).not.toHaveProperty("node_template_id");
  });

  it("handles empty config (subgraph nodes)", () => {
    const nodes = [createAgentNode("a1")];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].config).toEqual({});
  });

  it("sends the imported prompt's template_format (#2075)", () => {
    const nodes = [
      {
        id: "p1",
        type: "llm_prompt",
        position: { x: 0, y: 0 },
        data: {
          label: "imported_prompt",
          node_template_id: "tpl-prompt",
          config: { prompt_template_id: "pt-1", prompt_version_id: null },
          _initialConfig: {
            prompt_template_id: "pt-1",
            templateFormat: "jinja",
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [],
          },
        },
      },
    ];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].prompt_template.template_format).toBe("jinja");
  });

  it("sends template_format from a saved node's prompt configuration", () => {
    const nodes = [
      {
        id: "p1",
        type: "llm_prompt",
        position: { x: 0, y: 0 },
        data: {
          label: "saved_prompt",
          config: {
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [],
            payload: {
              promptConfig: [{ configuration: { template_format: "jinja" } }],
            },
          },
        },
      },
    ];
    const result = buildVersionPayload(nodes, []);
    expect(result.nodes[0].prompt_template.template_format).toBe("jinja");
  });
});

// ---------------------------------------------------------------------------
// parseVersionResponse
// ---------------------------------------------------------------------------
describe("parseVersionResponse", () => {
  it("returns empty arrays for null/undefined input", () => {
    expect(parseVersionResponse(null)).toEqual({ nodes: [], edges: [] });
    expect(parseVersionResponse(undefined)).toEqual({ nodes: [], edges: [] });
  });

  it("returns empty arrays when nodes array is empty", () => {
    expect(parseVersionResponse({ nodes: [] })).toEqual({
      nodes: [],
      edges: [],
    });
  });

  it("maps atomic API type to LLM_PROMPT node type", () => {
    const apiData = {
      nodes: [
        {
          id: "n1",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "My Prompt",
          position: { x: 100, y: 200 },
          promptTemplate: {
            model: "gpt-4",
            messages: [{ role: "user", content: "Hi" }],
          },
          ports: [],
        },
      ],
      nodeConnections: [],
    };
    const result = parseVersionResponse(apiData);
    expect(result.nodes[0].type).toBe("llm_prompt");
    expect(result.nodes[0].data.label).toBe("My Prompt");
    expect(result.nodes[0].position).toEqual({ x: 100, y: 200 });
  });

  it("maps subgraph API type to AGENT node type", () => {
    const apiData = {
      nodes: [
        {
          id: "a1",
          type: "subgraph",
          name: "Agent",
          refGraphVersionId: "v-99",
          refGraphId: "g-1",
          config: {},
          ports: [],
        },
      ],
      nodeConnections: [],
    };
    const result = parseVersionResponse(apiData);
    expect(result.nodes[0].type).toBe("agent");
    expect(result.nodes[0].data.ref_graph_version_id).toBe("v-99");
    expect(result.nodes[0].data.graphId).toBe("g-1");
  });

  it("reconstructs ports with display_name on atomic nodes", () => {
    const apiData = {
      nodes: [
        {
          id: "n1",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Node",
          promptTemplate: { model: "gpt-4", messages: [] },
          ports: [
            {
              id: "port-1",
              key: "response",
              display_name: "response",
              direction: "output",
              data_schema: { type: "string" },
              required: false,
            },
          ],
        },
      ],
      nodeConnections: [],
    };
    const result = parseVersionResponse(apiData);
    const ports = result.nodes[0].data.ports;
    expect(ports).toHaveLength(1);
    expect(ports[0].id).toBe("port-1");
    expect(ports[0].display_name).toBe("response");
  });

  it("maps nodeConnections to edges with source/target node IDs", () => {
    const apiData = {
      nodes: [
        {
          id: "n1",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Source",
          promptTemplate: { model: "gpt-4", messages: [] },
          ports: [],
        },
        {
          id: "n2",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Target",
          promptTemplate: { model: "gpt-4", messages: [] },
          ports: [],
        },
      ],
      nodeConnections: [{ id: "nc1", sourceNodeId: "n1", targetNodeId: "n2" }],
    };
    const result = parseVersionResponse(apiData);
    expect(result.edges).toHaveLength(1);
    expect(result.edges[0].source).toBe("n1");
    expect(result.edges[0].target).toBe("n2");
  });

  it("maps backend snake_case nodes and node_connections to graph data", () => {
    const apiData = {
      nodes: [
        {
          id: "n1",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Source",
          node_template_id: "tpl-backend",
          prompt_template: {
            prompt_template_id: "pt-1",
            prompt_version_id: "pv-1",
            model: "gpt-4",
            messages: [{ role: "user", content: "Hi" }],
            response_format: "text",
          },
          ports: [
            {
              id: "port-1",
              key: "response",
              display_name: "response",
              direction: "output",
              data_schema: { type: "string" },
              required: true,
            },
          ],
        },
        {
          id: "n2",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Target",
          node_template_id: "tpl-backend",
          prompt_template: {
            prompt_template_id: "pt-2",
            prompt_version_id: "pv-2",
            model: "gpt-4",
            messages: [],
          },
          ports: [],
        },
      ],
      node_connections: [
        { id: "nc-backend", source_node_id: "n1", target_node_id: "n2" },
      ],
    };

    const result = parseVersionResponse(apiData);

    expect(result.nodes[0].data.node_template_id).toBe("tpl-backend");
    expect(result.nodes[0].data.prompt_template_id).toBe("pt-1");
    expect(result.nodes[0].data.prompt_version_id).toBe("pv-1");
    expect(result.nodes[0].data.ports[0].display_name).toBe("response");
    expect(result.edges).toEqual([
      { id: "nc-backend", source: "n1", target: "n2" },
    ]);
  });

  it("maps backend snake_case subgraph references", () => {
    const apiData = {
      nodes: [
        {
          id: "agent-1",
          type: "subgraph",
          name: "Nested Agent",
          ref_graph_version_id: "version-backend",
          ref_graph_id: "graph-backend",
          input_mappings: [{ key: "topic", value: "source.response" }],
          ports: [
            {
              id: "port-agent",
              key: "topic",
              display_name: "topic",
              direction: "input",
              data_schema: { type: "string" },
              required: true,
              ref_port_id: "ref-port-1",
            },
          ],
        },
      ],
      node_connections: [],
    };

    const result = parseVersionResponse(apiData);

    expect(result.nodes[0].data.graphId).toBe("graph-backend");
    expect(result.nodes[0].data.versionId).toBe("version-backend");
    expect(result.nodes[0].data.ref_graph_version_id).toBe("version-backend");
    expect(result.nodes[0].data.config.payload.inputMappings).toEqual([
      { key: "topic", value: "source.response" },
    ]);
    expect(result.nodes[0].data.ports[0].ref_port_id).toBe("ref-port-1");
  });

  it("transforms API promptTemplate to form config (string content → block array)", () => {
    const apiData = {
      nodes: [
        {
          id: "n1",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Node",
          promptTemplate: {
            model: "gpt-4",
            messages: [{ role: "user", content: "Hello world" }],
          },
          ports: [],
        },
      ],
      nodeConnections: [],
    };
    const result = parseVersionResponse(apiData);
    const config = result.nodes[0].data.config;
    expect(config.modelConfig.model).toBe("gpt-4");
    // System placeholder is prepended when API has no system message
    expect(config.messages[0]).toEqual({
      id: "msg-sys",
      role: "system",
      content: [{ type: "text", text: "" }],
    });
    expect(config.messages[1].content).toEqual([
      { type: "text", text: "Hello world" },
    ]);
    expect(config.messages[1].id).toBe("msg-0");
  });

  it("preserves raw API promptTemplate in promptConfig for model parameters", () => {
    const promptTemplate = {
      model: "gpt-4",
      messages: [],
      temperature: 0.7,
      max_tokens: 100,
    };
    const apiData = {
      nodes: [
        {
          id: "n1",
          type: "atomic",
          node_template_name: "llm_prompt",
          name: "Node",
          promptTemplate,
          ports: [],
        },
      ],
      nodeConnections: [],
    };
    const result = parseVersionResponse(apiData);
    const promptConfig = result.nodes[0].data.config.payload.promptConfig;
    // The configuration spreads the promptTemplate plus normalizes responseFormat
    expect(promptConfig[0].configuration.model).toBe("gpt-4");
    expect(promptConfig[0].configuration.temperature).toBe(0.7);
    expect(promptConfig[0].configuration.max_tokens).toBe(100);
  });
});

// ---------------------------------------------------------------------------
// Round-trip test
// ---------------------------------------------------------------------------
describe("round-trip: buildVersionPayload → parseVersionResponse", () => {
  it("preserves node types and basic content", () => {
    const sourceNode = createPromptNode("p1", {
      ports: [
        {
          temp_id: "p1-out",
          key: "response",
          display_name: "response",
          direction: "output",
          data_schema: { type: "string" },
          required: false,
        },
      ],
    });
    // Put ports in node.data.ports for buildVersionPayload to pick up
    sourceNode.data.ports = sourceNode.data.config.payload.ports;

    const payload = buildVersionPayload([sourceNode], []);
    // Simulate API response format (camelCased fields)
    const apiResponse = {
      nodes: payload.nodes.map((n) => ({
        id: n.id,
        type: n.type,
        name: n.name,
        promptTemplate: n.prompt_template,
        position: n.position,
        nodeTemplateId: n.node_template_id,
        node_template_name: "llm_prompt",
        ports: (n.ports || []).map((p) => ({
          id: p.id,
          key: p.key,
          display_name: p.display_name,
          direction: p.direction,
          data_schema: p.data_schema,
          required: p.required,
        })),
      })),
      nodeConnections: [],
    };

    const parsed = parseVersionResponse(apiResponse);
    expect(parsed.nodes[0].type).toBe("llm_prompt");
    expect(parsed.nodes[0].data.config.modelConfig.model).toBe("gpt-4");
  });
});

// ---------------------------------------------------------------------------
// Edge cases
// ---------------------------------------------------------------------------
describe("edge cases", () => {
  describe("buildVersionPayload", () => {
    it("handles node with data = null without crashing", () => {
      const nodes = [
        { id: "n1", type: "llm_prompt", position: { x: 0, y: 0 }, data: null },
      ];
      const result = buildVersionPayload(nodes, []);
      expect(result.nodes).toHaveLength(1);
      // prompt_template is null when config is empty/missing
      expect(result.nodes[0].prompt_template).toBeNull();
    });

    it("handles node with data = undefined without crashing", () => {
      const nodes = [
        { id: "n1", type: "llm_prompt", position: { x: 0, y: 0 } },
      ];
      const result = buildVersionPayload(nodes, []);
      expect(result.nodes).toHaveLength(1);
      expect(result.nodes[0].prompt_template).toBeNull();
    });

    it("includes all edges in node_connections (no port filtering)", () => {
      const nodes = [createPromptNode("n1")];
      const edges = [
        {
          id: "e1",
          source: "n1",
          target: "non-existent",
          sourceHandle: "response",
          targetHandle: "input",
        },
      ];
      const result = buildVersionPayload(nodes, edges);
      // Current implementation maps all edges to node_connections
      expect(result.node_connections).toHaveLength(1);
      expect(result.node_connections[0].source_node_id).toBe("n1");
      expect(result.node_connections[0].target_node_id).toBe("non-existent");
    });

    it("handles modelConfig: null (not undefined)", () => {
      const nodes = [
        {
          id: "n1",
          type: "llm_prompt",
          position: { x: 0, y: 0 },
          data: { label: "Test", config: { modelConfig: null, messages: [] } },
        },
      ];
      const result = buildVersionPayload(nodes, []);
      // buildPromptTemplateForApi returns null when model is missing
      expect(result.nodes[0].prompt_template).toBeNull();
    });
  });

  describe("parseVersionResponse", () => {
    it("handles ports missing id field", () => {
      const apiData = {
        nodes: [
          {
            id: "n1",
            type: "atomic",
            node_template_name: "llm_prompt",
            name: "Node 1",
            promptTemplate: { model: "gpt-4", messages: [] },
            position: { x: 0, y: 0 },
            ports: [
              { key: "response", display_name: "response", direction: "output" },
            ],
          },
        ],
        nodeConnections: [],
      };
      const result = parseVersionResponse(apiData);
      expect(result.nodes).toHaveLength(1);
      // Port should still be reconstructed
      expect(result.nodes[0].data.ports[0].display_name).toBe("response");
    });

    it("handles orphaned edges (referencing non-existent ports)", () => {
      const apiData = {
        nodes: [
          {
            id: "n1",
            type: "atomic",
            node_template_name: "llm_prompt",
            name: "Node 1",
            promptTemplate: { model: "gpt-4", messages: [] },
            position: { x: 0, y: 0 },
            ports: [
              {
                id: "p1",
                key: "response",
                display_name: "response",
                direction: "output",
              },
            ],
          },
        ],
        // nodeConnections with missing source/target are filtered
        nodeConnections: [{ sourceNodeId: null, targetNodeId: null }],
      };
      const result = parseVersionResponse(apiData);
      // Connections with null source/target are filtered out
      expect(result.edges).toHaveLength(0);
    });

    it("handles messages: null in API promptTemplate", () => {
      const apiData = {
        nodes: [
          {
            id: "n1",
            type: "atomic",
            node_template_name: "llm_prompt",
            name: "Node 1",
            promptTemplate: { model: "gpt-4", messages: null },
            position: { x: 0, y: 0 },
            ports: [],
          },
        ],
        nodeConnections: [],
      };
      const result = parseVersionResponse(apiData);
      // System placeholder is prepended even when messages is null
      expect(result.nodes[0].data.config.messages).toEqual([
        {
          id: "msg-sys",
          role: "system",
          content: [{ type: "text", text: "" }],
        },
      ]);
    });

    it("handles null apiData", () => {
      expect(parseVersionResponse(null)).toEqual({ nodes: [], edges: [] });
    });

    it("handles undefined apiData", () => {
      expect(parseVersionResponse(undefined)).toEqual({ nodes: [], edges: [] });
    });

    it("handles apiData with null nodes", () => {
      expect(parseVersionResponse({ nodes: null })).toEqual({
        nodes: [],
        edges: [],
      });
    });
  });

  describe("flattenContentToString", () => {
    it("returns empty string for non-standard content blocks (missing .text)", () => {
      const nodes = [
        createPromptNode("p1", {
          config: {
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [
              {
                role: "user",
                content: [{ type: "image", url: "http://example.com" }],
              },
            ],
            payload: { ports: [] },
          },
        }),
      ];
      const result = buildVersionPayload(nodes, []);
      const pt = result.nodes[0].prompt_template;
      // Content blocks are passed through as arrays now
      expect(pt.messages[0].content).toEqual([
        { type: "image", url: "http://example.com" },
      ]);
    });

    it("handles mixed standard and non-standard blocks", () => {
      const nodes = [
        createPromptNode("p1", {
          config: {
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [
              {
                role: "user",
                content: [
                  { type: "text", text: "Hello " },
                  { type: "image" },
                  { type: "text", text: "world" },
                ],
              },
            ],
            payload: { ports: [] },
          },
        }),
      ];
      const result = buildVersionPayload(nodes, []);
      const pt = result.nodes[0].prompt_template;
      // Content blocks are passed through as arrays
      expect(pt.messages[0].content).toEqual([
        { type: "text", text: "Hello " },
        { type: "image" },
        { type: "text", text: "world" },
      ]);
    });

    it("handles null content", () => {
      const nodes = [
        createPromptNode("p1", {
          config: {
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [{ role: "user", content: null }],
            payload: { ports: [] },
          },
        }),
      ];
      const result = buildVersionPayload(nodes, []);
      const pt = result.nodes[0].prompt_template;
      // null content becomes [{ type: "text", text: "" }]
      expect(pt.messages[0].content).toEqual([{ type: "text", text: "" }]);
    });

    it("handles number content (non-string, non-array)", () => {
      const nodes = [
        createPromptNode("p1", {
          config: {
            modelConfig: { model: "gpt-4", modelDetail: {} },
            messages: [{ role: "user", content: 42 }],
            payload: { ports: [] },
          },
        }),
      ];
      const result = buildVersionPayload(nodes, []);
      const pt = result.nodes[0].prompt_template;
      // non-array content gets wrapped with the raw value
      expect(pt.messages[0].content).toEqual([{ type: "text", text: 42 }]);
    });
  });

  describe("position sanitization and fallback placement", () => {
    it("coerces malformed positions to {} in buildVersionPayload while preserving valid coordinates", () => {
      const nodes = [
        { id: "n1", type: "llm_prompt", position: { x: null }, data: {} },
        {
          id: "n2",
          type: "llm_prompt",
          position: { x: NaN, y: undefined },
          data: {},
        },
        { id: "n3", type: "llm_prompt", position: { x: 1 }, data: {} },
        { id: "n4", type: "llm_prompt", position: [1, 2], data: {} },
        {
          id: "n5",
          type: "llm_prompt",
          position: { x: 120, y: 240, z: 3 },
          data: {},
        },
      ];
      const result = buildVersionPayload(nodes, []);
      expect(result.nodes.map((n) => n.position)).toEqual([
        {},
        {},
        {},
        {},
        { x: 120, y: 240, z: 3 },
      ]);
    });

    it("coerces malformed stored positions to { x: 0, y: 0 } in parseVersionResponse", () => {
      const result = parseVersionResponse({
        nodes: [
          {
            id: "n1",
            type: "atomic",
            node_template_name: "llm_prompt",
            name: "Bad null",
            position: { x: null },
          },
          { id: "n2", type: "atomic", name: "Empty", position: {} },
          { id: "n3", type: "atomic", name: "List", position: [1, 2] },
          {
            id: "n4",
            type: "atomic",
            node_template_name: "llm_prompt",
            name: "Valid",
            position: { x: 10, y: 20 },
          },
        ],
        node_connections: [],
      });
      expect(result.nodes.map((n) => n.position)).toEqual([
        { x: 0, y: 0 },
        { x: 0, y: 0 },
        { x: 0, y: 0 },
        { x: 10, y: 20 },
      ]);
      expect(sanitizeNodePosition({ x: 5, y: 6 })).toEqual({ x: 5, y: 6 });
      expect(sanitizeNodePosition({ x: "5", y: 6 })).toEqual({});
    });

    it("guards calculateNodePosition when the last node has an empty or non-finite position", () => {
      expect(calculateNodePosition([])).toEqual({ x: 100, y: 0 });
      expect(calculateNodePosition([{ id: "n1", position: {} }])).toEqual({
        x: 100,
        y: 0,
      });
      expect(
        calculateNodePosition([{ id: "n1", position: { x: null } }]),
      ).toEqual({ x: 100, y: 0 });
      expect(
        calculateNodePosition([{ id: "n1", position: { x: 50, y: 25 } }]),
      ).toEqual({ x: 50 + NODE_X_OFFSET, y: 25 });
    });
  });
});
