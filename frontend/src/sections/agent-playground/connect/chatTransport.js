// How a chat endpoint is talked to, and how its turns and replies are mapped.
// The backend stores the result as the agent's `chat_transport` config.

export const CHAT_TRANSPORTS = [
  { value: "http", label: "HTTP" },
  { value: "sse", label: "SSE" },
  { value: "websocket", label: "WebSocket" },
  { value: "process", label: "Process" },
];

export const chatTransportLabel = (value) =>
  CHAT_TRANSPORTS.find((one) => one.value === value)?.label ?? value;

export const EMPTY_MAPPING = {
  requestTemplate: "",
  textPath: "",
  completionPath: "",
  completionValue: "",
  sessionPath: "",
};

export const URL_PLACEHOLDERS = {
  http: "https://your-agent.example.com/v1/chat/completions",
  sse: "https://your-agent.example.com/chat/stream",
  websocket: "wss://your-agent.example.com/chat",
};

export const CAPABILITIES = [
  { key: "start", label: "Start" },
  { key: "one_turn", label: "One turn" },
  { key: "multi_turn", label: "Multi-turn" },
  { key: "streaming", label: "Streaming" },
  { key: "cancel", label: "Cancel" },
];

/** Why `raw` is not a URL this transport can reach, or null. */
export const endpointUrlErrorOf = (transport, raw) => {
  const value = String(raw || "").trim();
  if (!value) return null;
  const websocket = transport === "websocket";
  const allowed = websocket ? ["ws:", "wss:"] : ["http:", "https:"];
  const wanted = websocket
    ? "a ws:// or wss:// endpoint URL"
    : "an http:// or https:// endpoint URL";
  try {
    const parsed = new URL(value);
    return allowed.includes(parsed.protocol) ? null : `Use ${wanted}`;
  } catch {
    return `Enter ${wanted}`;
  }
};

// "true", "3" and the like keep their JSON type; anything else is a string.
const matchValue = (raw) => {
  const value = String(raw).trim();
  try {
    const parsed = JSON.parse(value);
    if (["boolean", "number"].includes(typeof parsed)) return parsed;
  } catch {
    // a plain word
  }
  return value;
};

/**
 * The `chat_transport` a mapping saves as, or `{ error }` naming what is missing.
 * Plain HTTP saves nothing extra; a process agent can't be saved here.
 */
export function buildChatTransport(transport, mapping) {
  if (transport === "http") return { value: null };
  if (transport === "process") {
    return { error: "Process agents connect by uploading their code" };
  }
  const template = String(mapping.requestTemplate || "").trim();
  const textPath = String(mapping.textPath || "").trim();
  const completionPath = String(mapping.completionPath || "").trim();
  const completionValue = String(mapping.completionValue || "").trim();
  const sessionPath = String(mapping.sessionPath || "").trim();
  if (transport === "websocket" && !template) {
    // The platform's own message format: nothing to map.
    return { value: { transport } };
  }
  if (!template) return { error: "Add the request body the agent takes" };
  let requestTemplate;
  try {
    requestTemplate = JSON.parse(template);
  } catch {
    return { error: "The request body must be valid JSON" };
  }
  if (!textPath) return { error: "Add the path of the reply text" };
  if (transport === "sse" && !completionPath) {
    return { error: "Add the path that marks the reply's end" };
  }
  if (completionPath && !completionValue) {
    return { error: "Add the value that marks the reply's end" };
  }
  const rules = completionPath
    ? {
        completion: {
          path: completionPath,
          values: [matchValue(completionValue)],
        },
        text: [{ mode: "delta", path: textPath }],
      }
    : null;
  if (transport === "sse") {
    return {
      value: { transport, request_template: requestTemplate, sse: rules },
    };
  }
  return {
    value: {
      transport,
      request_template: requestTemplate,
      ...(rules ? { frames: rules } : { response_path: textPath }),
      ...(sessionPath ? { session_path: sessionPath } : {}),
    },
  };
}

/** One line on whether turn 2 landed in turn 1's conversation. */
export function continuityText(check) {
  if (!check) return "";
  if (check.passed && check.method === "session_id") {
    return "Turn 2 stayed in the same conversation: the agent sent back the same session id.";
  }
  if (check.passed) {
    return "Turn 2 stayed in the same conversation: the agent remembered what turn 1 said.";
  }
  const failed = (check.turns || []).find((turn) => !turn.success);
  if (failed?.error) return `The check didn't pass: ${failed.error}.`;
  return "Turn 2 didn't land in the same conversation: the agent forgot what turn 1 said.";
}

const CAPABILITY_STATUS = {
  ok: { status: "passed", label: "Works" },
  failed: { status: "failed", label: "Failed" },
  not_supported: { status: "skipped", label: "Not supported" },
  not_checked: { status: "not_run", label: "Not checked" },
};

export const capabilityStatusOf = (value) =>
  CAPABILITY_STATUS[value] || CAPABILITY_STATUS.not_checked;
