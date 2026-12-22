// Node-template fixtures shaped like GET /agent-playground/node-templates/.

export const HTTP_TEMPLATE = {
  id: "tpl-http",
  name: "web_fetch",
  display_name: "HTTP request",
  description: "Call an HTTP endpoint",
  presentation: {
    icon: "http",
    color: "neutral",
    palette_order: 50,
    output_handles: "single",
    port_label: null,
    run_output: { ports: { body: "json", status: "text" } },
  },
  form: {
    config_schema: {
      type: "object",
      required: ["method", "url"],
      properties: {
        method: { enum: ["GET", "POST", "PUT", "DELETE"] },
        url: { type: "string", title: "URL", maxLength: 2000 },
        headers: {
          type: "array",
          maxItems: 2,
          items: {
            type: "object",
            properties: {
              name: { type: "string" },
              value: { type: "string" },
            },
          },
        },
        body: { type: "string" },
        timeout_seconds: {
          type: "integer",
          minimum: 1,
          maximum: 60,
          default: 30,
        },
      },
    },
    ui_schema: {
      "ui:order": ["method", "url", "headers", "body", "*"],
      body: {
        "ui:widget": "rich-text-editor",
        "ui:options": { language: "json" },
      },
      headers: { "ui:itemTitle": "{name}", "ui:addLabel": "Add header" },
    },
    default_config: {
      method: "GET",
      url: "",
      headers: [],
      timeout_seconds: 30,
    },
  },
  ports: { derives_ports: true },
  availability: { palette: true, editable: true, reason: null },
};

export const CONDITIONAL_TEMPLATE = {
  id: "tpl-cond",
  name: "conditional",
  display_name: "If/Else",
  description: "Route the workflow",
  presentation: {
    icon: "branch",
    color: "info",
    palette_order: 30,
    output_handles: "per_port",
    port_label: "metadata.branch_label",
    run_output: { ports: { "*": "json" }, summary: "branch-taken" },
  },
  form: {
    config_schema: {
      type: "object",
      properties: {
        branches: {
          type: "array",
          items: {
            type: "object",
            properties: {
              id: { type: "string" },
              label: { type: "string" },
            },
          },
        },
      },
    },
    ui_schema: {},
    default_config: { branches: [{ id: "if", label: "If" }] },
  },
  ports: { derives_ports: true },
  availability: { palette: true, editable: true, reason: null },
};

export const CODE_TEMPLATE_OFF = {
  id: "tpl-code",
  name: "code_execution",
  display_name: "Code",
  description: "Run code",
  presentation: {
    icon: "code",
    color: "neutral",
    palette_order: 60,
    output_handles: "single",
    port_label: null,
    run_output: null,
  },
  form: {
    config_schema: { type: "object", properties: {} },
    ui_schema: {},
    default_config: {},
  },
  ports: { derives_ports: true },
  availability: {
    palette: false,
    editable: false,
    reason: "Code execution is turned off on this deployment.",
  },
};

export const LLM_TEMPLATE = {
  id: "tpl-llm",
  name: "llm_prompt",
  display_name: "LLM Prompt",
  description: "Prompt a model",
  presentation: {
    icon: "prompt",
    color: "neutral",
    palette_order: 10,
    output_handles: "single",
    port_label: null,
    run_output: null,
  },
  form: { config_schema: {}, ui_schema: {}, default_config: {} },
  ports: { derives_ports: false },
  availability: { palette: true, editable: true, reason: null },
};

export const ALL_TEMPLATES = [
  LLM_TEMPLATE,
  CONDITIONAL_TEMPLATE,
  HTTP_TEMPLATE,
  CODE_TEMPLATE_OFF,
];

export const outputPort = (name, extra = {}) => ({
  id: `port-${name}`,
  key: name,
  display_name: name,
  direction: "output",
  data_schema: {},
  ...extra,
});
