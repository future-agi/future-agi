/** Horizontal px offset when placing a new node to the right of an existing one. */
export const NODE_X_OFFSET = 450;

export const NODE_TYPES = {
  LLM_PROMPT: "llm_prompt",
  AGENT: "agent",
  HTTP_REQUEST: "http_request",
  // Any step the API offers and this builder has no form for (If/Else,
  // Evaluation, ...). It is shown, connected and moved here, never rewritten.
  API_STEP: "api_step",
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
  [NODE_TYPES.AGENT]: AGENT_NODE,
  [NODE_TYPES.API_STEP]: {
    id: NODE_TYPES.API_STEP,
    title: "API step",
    description: "Set up through the API",
    iconSrc: "/assets/icons/ic_rounded_square.svg",
    color: "status.info.fg",
  },
};

const API_STEP_TITLES = {
  conditional: "If/Else",
  eval: "Evaluation",
  code_execution: "Custom code execution",
};

/** Title, icon and description of a canvas node; an API step by its template. */
export function getNodeTypeConfig(node) {
  const config = NODE_TYPE_CONFIG[node?.type];
  if (node?.type !== NODE_TYPES.API_STEP) return config;
  const templateName = node.data?.node_template_name;
  return {
    ...config,
    title: API_STEP_TITLES[templateName] || templateName || config.title,
  };
}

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
// One link and nothing else: a sentence or a list of links stays text.
export const IMAGE_URL_RE = /^https?:\/\/\S+\.(png|jpe?g|webp|gif)(\?\S*)?$/i;
