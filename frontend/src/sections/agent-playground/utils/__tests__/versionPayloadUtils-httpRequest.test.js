import { describe, it, expect } from "vitest";
import {
  buildVersionPayload,
  parseVersionResponse,
} from "../versionPayloadUtils";
import { API_NODE_TYPES, NODE_TYPES } from "../constants";

function createApiHttpNode(overrides = {}) {
  return {
    id: "http-1",
    type: API_NODE_TYPES.ATOMIC,
    name: "Fetch users",
    node_template_id: "tpl-http",
    node_template_name: "http_request",
    position: { x: 10, y: 20 },
    config: {
      method: "POST",
      url: "https://api.example.com/users/{{user_id}}",
      headers: { "X-Api-Key": "{{api_key}}" },
      body: '{"name": "{{name}}"}',
      auth: { type: "bearer", token: "{{token}}" },
      timeout: 15,
      retries: 2,
    },
    ports: [
      {
        id: "port-in-1",
        key: "custom",
        display_name: "user_id",
        direction: "input",
        data_schema: { type: "string" },
        required: true,
      },
      {
        id: "port-out-1",
        key: "response",
        display_name: "response",
        direction: "output",
        data_schema: { type: "object" },
        required: true,
      },
    ],
    ...overrides,
  };
}

describe("parseVersionResponse — http_request nodes", () => {
  it("maps atomic nodes with node_template_name http_request to HTTP_REQUEST type", () => {
    const { nodes } = parseVersionResponse({ nodes: [createApiHttpNode()] });
    expect(nodes[0].type).toBe(NODE_TYPES.HTTP_REQUEST);
  });

  it("keeps atomic nodes without template name as LLM_PROMPT", () => {
    const apiNode = createApiHttpNode();
    delete apiNode.node_template_name;
    const { nodes } = parseVersionResponse({ nodes: [apiNode] });
    expect(nodes[0].type).toBe(NODE_TYPES.LLM_PROMPT);
  });

  it("carries raw config onto the node data", () => {
    const { nodes } = parseVersionResponse({ nodes: [createApiHttpNode()] });
    expect(nodes[0].data.config).toEqual({
      method: "POST",
      url: "https://api.example.com/users/{{user_id}}",
      headers: { "X-Api-Key": "{{api_key}}" },
      body: '{"name": "{{name}}"}',
      auth: { type: "bearer", token: "{{token}}" },
      timeout: 15,
      retries: 2,
    });
  });

  it("carries node_template_id and node_template_name", () => {
    const { nodes } = parseVersionResponse({ nodes: [createApiHttpNode()] });
    expect(nodes[0].data.node_template_id).toBe("tpl-http");
    expect(nodes[0].data.node_template_name).toBe("http_request");
  });

  it("defaults config to empty object when missing", () => {
    const apiNode = createApiHttpNode();
    delete apiNode.config;
    const { nodes } = parseVersionResponse({ nodes: [apiNode] });
    expect(nodes[0].data.config).toEqual({});
  });

  it("maps ports with direction and schema", () => {
    const { nodes } = parseVersionResponse({ nodes: [createApiHttpNode()] });
    const ports = nodes[0].data.ports;
    expect(ports).toHaveLength(2);
    expect(ports[0]).toMatchObject({
      id: "port-in-1",
      key: "custom",
      display_name: "user_id",
      direction: "input",
    });
    expect(ports[1]).toMatchObject({
      id: "port-out-1",
      key: "response",
      direction: "output",
    });
  });

  it("accepts camelCase API shape (nodeTemplateName)", () => {
    const apiNode = createApiHttpNode();
    apiNode.nodeTemplateName = "http_request";
    delete apiNode.node_template_name;
    const { nodes } = parseVersionResponse({ nodes: [apiNode] });
    expect(nodes[0].type).toBe(NODE_TYPES.HTTP_REQUEST);
  });
});

describe("buildVersionPayload — http_request nodes", () => {
  const httpConfig = {
    method: "GET",
    url: "https://api.example.com/users/{{user_id}}",
    headers: { Authorization: "{{auth_header}}" },
    body: null,
    auth: { type: "none" },
    timeout: 10,
    retries: 1,
  };

  function storeHttpNode() {
    return {
      id: "http-1",
      type: NODE_TYPES.HTTP_REQUEST,
      position: { x: 1, y: 2 },
      data: {
        label: "fetch_user",
        node_template_id: "tpl-http",
        config: httpConfig,
        ports: [
          {
            id: "port-out-1",
            key: "response",
            display_name: "response",
            direction: "output",
            data_schema: {},
          },
        ],
      },
    };
  }

  it("sends the node config and no prompt template", () => {
    const payload = buildVersionPayload([storeHttpNode()], []);
    const [apiNode] = payload.nodes;
    expect(apiNode.type).toBe(API_NODE_TYPES.ATOMIC);
    expect(apiNode.node_template_id).toBe("tpl-http");
    expect(apiNode.config).toEqual(httpConfig);
    expect(apiNode.prompt_template).toBeUndefined();
    expect(apiNode.ports.map((p) => p.display_name)).toEqual(["response"]);
  });

  it("round-trips config through parseVersionResponse", () => {
    const payload = buildVersionPayload([storeHttpNode()], []);
    const parsed = parseVersionResponse({
      nodes: [
        {
          ...payload.nodes[0],
          node_template_name: "http_request",
          ports: [],
        },
      ],
      node_connections: [],
    });
    expect(parsed.nodes[0].type).toBe(NODE_TYPES.HTTP_REQUEST);
    expect(parsed.nodes[0].data.config).toEqual(httpConfig);
  });

  it("normalizes prompt output ports while keeping HTTP node output ports unchanged", () => {
    const promptNode = {
      id: "prompt-1",
      type: NODE_TYPES.LLM_PROMPT,
      position: { x: 0, y: 0 },
      data: {
        label: "summarize",
        node_template_id: "tpl-prompt",
        config: {
          modelConfig: {
            model: "gpt-4o",
            responseFormat: "text",
          },
          messages: [
            {
              id: "msg-1",
              role: "user",
              content: [{ type: "text", text: "Summarize {{response}}" }],
            },
          ],
        },
        ports: [
          {
            id: "prompt-out-1",
            key: "response",
            display_name: "response",
            direction: "output",
            data_schema: { type: "object" },
          },
        ],
      },
    };
    const httpNode = {
      ...storeHttpNode(),
      data: {
        ...storeHttpNode().data,
        ports: [
          {
            id: "port-out-1",
            key: "response",
            display_name: "response",
            direction: "output",
            data_schema: { type: "object" },
          },
        ],
      },
    };

    const payload = buildVersionPayload(
      [promptNode, httpNode],
      [{ source: "http-1", target: "prompt-1" }],
    );

    expect(payload.nodes).toHaveLength(2);
    const [apiPrompt, apiHttp] = payload.nodes;

    expect(apiPrompt.prompt_template).toMatchObject({ model: "gpt-4o" });
    expect(apiPrompt.ports).toHaveLength(1);
    expect(apiPrompt.ports[0].data_schema).toEqual({ type: "string" });

    expect(apiHttp.config).toEqual(httpConfig);
    expect(apiHttp.prompt_template).toBeUndefined();
    expect(apiHttp.ports).toHaveLength(1);
    expect(apiHttp.ports[0].data_schema).toEqual({ type: "object" });
  });
});
