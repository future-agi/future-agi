// The eval template as GET /node-templates/ serves it (templates/eval_node.py).
export const EVAL_ITEM_SCHEMA = {
  type: "object",
  required: ["key", "eval_template_id"],
  properties: {
    key: {
      type: "string",
      pattern: "^[a-z][a-z0-9_]{0,39}$",
      not: { const: "passthrough" },
    },
    eval_template_id: { type: "string" },
    version_number: { type: ["integer", "null"], minimum: 1 },
    mapping: { type: ["object", "null"] },
    model: { type: ["string", "null"] },
    params: { type: ["object", "null"] },
    pass_threshold: { type: ["number", "null"], minimum: 0, maximum: 1 },
  },
};

export const EVAL_TEMPLATE = {
  id: "tpl-eval",
  name: "eval",
  display_name: "Evaluation",
  description: "Run evaluations on values from upstream nodes.",
  icon: null,
  categories: ["evaluation"],
  contract_version: 1,
  presentation: {
    icon: "eval",
    color: "neutral",
    palette_order: 20,
    output_handles: "single",
    port_label: null,
    run_output: {
      layout: "columns",
      ports: { "*": "eval-result", passthrough: "hidden" },
      summary: null,
    },
  },
  form: {
    config_schema: {
      type: "object",
      properties: {
        evaluators: {
          type: "array",
          title: "Evals",
          maxItems: 10,
          items: EVAL_ITEM_SCHEMA,
        },
      },
    },
    ui_schema: { evaluators: { "ui:widget": "eval-picker" } },
    default_config: { evaluators: [] },
  },
  ports: { derives_ports: true },
  availability: { palette: true, editable: true, reason: null },
};
