/** Horizontal px offset when placing a new node to the right of an existing one. */
export const NODE_X_OFFSET = 450;

export const NODE_TYPES = {
  LLM_PROMPT: "llm_prompt",
  AGENT: "agent",
  HTTP_REQUEST: "http_request",
  CODE_EXECUTION: "code_execution",
  CONDITIONAL: "conditional",
};

export const CODE_EXECUTION_LANGUAGES = [
  { value: "python", label: "Python" },
  { value: "javascript", label: "JavaScript" },
];

export const DEFAULT_CODE_SNIPPETS = {
  python: "def main(inputs):\n    return inputs\n",
  javascript: "function main(inputs) {\n  return inputs;\n}\n",
};

export const AGENT_NODE = {
  id: NODE_TYPES.AGENT,
  title: "Agent Node",
  description: "Run an agent through LLM",
  iconSrc: "/assets/icons/navbar/ic_agents.svg",
  color: "status.info.fg",
};

export const NODE_TYPE_CONFIG = {
  [NODE_TYPES.LLM_PROMPT]: {
    id: NODE_TYPES.LLM_PROMPT,
    title: "LLM Prompt",
    description: "Run a prompt against an LLM",
    iconSrc: "/assets/icons/ic_chat_single.svg",
    color: "status.warning.fg",
  },
  [NODE_TYPES.HTTP_REQUEST]: {
    id: NODE_TYPES.HTTP_REQUEST,
    title: "HTTP Request",
    description: "Make an HTTP request to an external API",
    iconSrc: "/assets/icons/integrations/cloud-storage.svg",
    color: "status.success.fg",
  },
  [NODE_TYPES.CODE_EXECUTION]: {
    id: NODE_TYPES.CODE_EXECUTION,
    title: "Code Execution",
    description: "Run Python or JavaScript code",
    iconSrc: "/assets/icons/ic_actions.svg",
    color: "status.info.fg",
  },
  [NODE_TYPES.CONDITIONAL]: {
    id: NODE_TYPES.CONDITIONAL,
    title: "If/Else",
    description:
      "Route the workflow based on conditions, values, or previous outputs",
    iconSrc: "/assets/icons/ic_branch.svg",
    color: "status.info.fg",
  },
  [NODE_TYPES.AGENT]: AGENT_NODE,
};

// Conditional (If/Else) Node Constants (mirrors backend conditions.py)
export const CONDITIONAL_ELSE_BRANCH_ID = "else";
export const CONDITIONAL_MAX_BRANCHES = 10;
export const CONDITIONAL_MAX_CONDITIONS_PER_BRANCH = 20;
export const CONDITIONAL_MAX_LABEL_CHARS = 100;
export const CONDITIONAL_MAX_TEMPLATE_CHARS = 2000;
export const CONDITIONAL_BRANCH_ID_RE = /^[a-z][a-z0-9_]{0,39}$/;

export const CONDITIONAL_TEMPLATE_FORMATS = [
  { value: "", label: "Plain variable" },
  { value: "mustache", label: "Mustache" },
  { value: "jinja2", label: "Jinja2" },
];

export const CONDITIONAL_TEMPLATE_FORMAT_VALUES = ["mustache", "jinja2"];

export const CONDITIONAL_OPERATORS = [
  { value: "==", label: "Equals (==)" },
  { value: "!=", label: "Not equals (!=)" },
  { value: ">", label: "Greater than (>)" },
  { value: "<", label: "Less than (<)" },
  { value: ">=", label: "Greater or equal (>=)" },
  { value: "<=", label: "Less or equal (<=)" },
  { value: "contains", label: "Contains" },
  { value: "not_contains", label: "Does not contain" },
  { value: "is_empty", label: "Is empty" },
  { value: "is_not_empty", label: "Is not empty" },
  { value: "is_null", label: "Is null" },
  { value: "is_not_null", label: "Is not null" },
  { value: "is_blank", label: "Is blank" },
  { value: "is_not_blank", label: "Is not blank" },
  { value: "matches", label: "Matches regex" },
];

export const CONDITIONAL_UNARY_OPERATORS = [
  "is_empty",
  "is_not_empty",
  "is_null",
  "is_not_null",
  "is_blank",
  "is_not_blank",
];

export const CONDITIONAL_LOGICAL_OPERATORS = [
  { value: "and", label: "AND" },
  { value: "or", label: "OR" },
];

export const DEFAULT_CONDITIONAL_BRANCHES = [
  {
    id: "if",
    label: "If",
    logical_operator: "and",
    conditions: [],
  },
];

export const AGENT_PLAYGROUND_TABS = [
  {
    id: "build",
    label: "Agent Builder",
    title: "Agent Builder",
    iconSrc: "/assets/icons/navbar/ic_agents.svg",
  },
  {
    id: "changelog",
    label: "Changelog",
    title: "Changelog",
    iconSrc: "/assets/icons/ic_history.svg",
  },
  {
    id: "executions",
    label: "Executions",
    title: "Executions",
    icon: "solar:rocket-linear",
  },
];

// API node types (backend schema)
export const API_NODE_TYPES = {
  ATOMIC: "atomic",
  SUBGRAPH: "subgraph",
};

// Port directions
export const PORT_DIRECTION = {
  INPUT: "input",
  OUTPUT: "output",
};

// Port keys
export const PORT_KEYS = {
  RESPONSE: "response",
  CUSTOM: "custom",
  INPUT: "input",
};

// Edge execution states
export const EDGE_STATE = {
  IDLE: "idle",
  ACTIVE: "active", // Data is flowing through this edge (green animated)
  WAITING: "waiting", // Source done, target not started (gray animated)
  COMPLETED: "completed",
};

// Version statuses
export const VERSION_STATUS = {
  DRAFT: "draft",
  ACTIVE: "active",
  INACTIVE: "inactive",
};

// Prompt Node Form Constants
export const MODEL_CONFIG_DEFAULTS = {
  model: "",
  modelDetail: {
    modelName: "",
    logoUrl: "",
    providers: "",
    isAvailable: false,
  },
  responseFormat: "",
  responseSchema: null,
  toolChoice: "auto",
  tools: [],
};

export const DEFAULT_RESPONSE_FORMAT_OPTIONS = [
  { value: "text", label: "Text" },
  { value: "json", label: "JSON" },
];

export const MODEL_PARAMS_TOOLTIPS = {
  Temperature:
    "Controls randomness: lowering results in less random completions.",
  "Max Tokens": "The maximum number of tokens to generate.",
  "Top P":
    "Controls diversity via nucleus sampling: 0.5 means half of all likelihood-weighted options are considered.",
  "Presence Penalty":
    "How much to penalize new tokens based on whether they appear in the text so far.",
  "Frequency Penalty":
    "How much to penalize new tokens based on their existing frequency in the text so far.",
};

export const DEFAULT_MAX_CONCURRENT_NODES = 10;
export const MAX_CONCURRENT_NODES_ERROR =
  "Step concurrency must be an integer greater than zero.";
// The stored column is a PostgreSQL integer.
export const MAX_CONCURRENT_NODES_LIMIT = 2147483647;
export const MAX_CONCURRENT_NODES_TOO_LARGE_ERROR = `Step concurrency must be at most ${MAX_CONCURRENT_NODES_LIMIT}.`;
export const MAX_CONCURRENT_NODES_SAVE_FAILED =
  "Could not save step concurrency. Try again.";

// Multimodal image support
export const IMAGE_ACCEPTED_TYPES = {
  "image/png": [".png"],
  "image/jpeg": [".jpg", ".jpeg"],
  "image/webp": [".webp"],
  "image/gif": [".gif"],
};
export const MAX_IMAGE_SIZE_BYTES = 20 * 1024 * 1024; // 20 MB
export const IMAGE_URL_RE = /^https?:\/\/.+\.(png|jpe?g|webp|gif)(\?.*)?$/i;
