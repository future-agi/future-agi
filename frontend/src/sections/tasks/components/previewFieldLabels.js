// Labels for the fields of the Matching row table. The raw key stays in the
// tooltip and in search, so it can still be found and mapped.
const FIELD_LABELS = {
  id: "ID",
  span_id: "Span ID",
  trace: "Trace",
  trace_id: "Trace",
  session: "Session",
  session_id: "Session",
  parent_span_id: "Parent span",
  project: "Project",
  project_id: "Project",
  project_version: "Project version",
  project_version_id: "Project version",
  observation_type: "Observation type",
  span_attributes: "Span attributes",
  span_events: "Span events",
  name: "Name",
  input: "Input",
  output: "Output",
  metadata: "Metadata",
  model: "Model",
  model_parameters: "Model parameters",
  provider: "Provider",
  status: "Status",
  status_message: "Status message",
  tags: "Tags",
  start_time: "Start time",
  end_time: "End time",
  created_at: "Created",
  updated_at: "Updated",
  latency: "Latency",
  latency_ms: "Latency (ms)",
  prompt_tokens: "Prompt tokens",
  completion_tokens: "Completion tokens",
  total_tokens: "Tokens",
  cost: "Spend",
  user_id: "User ID",
  end_user: "End user",
  external_id: "External ID",
  service_name: "Service name",
  input_images: "Input images",
};

const UPPER_WORDS = new Set(["id", "ids", "url", "llm", "api", "ip", "utc"]);

// snake_case or camelCase to a sentence: "first_token_ms" -> "First token ms".
function humanizeFieldKey(key) {
  const words = key
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((word) =>
      UPPER_WORDS.has(word.toLowerCase())
        ? word.toUpperCase()
        : word.toLowerCase(),
    );
  if (words.length === 0) return key;
  const [first, ...rest] = words;
  return [first.charAt(0).toUpperCase() + first.slice(1), ...rest].join(" ");
}

export function previewFieldLabel(key) {
  if (typeof key !== "string" || !key) return "";
  if (Object.prototype.hasOwnProperty.call(FIELD_LABELS, key))
    return FIELD_LABELS[key];
  // Dotted attribute names (llm.model_name) are how filters and evaluator
  // mappings name them, so they stay as sent.
  if (key.includes(".")) return key;
  return humanizeFieldKey(key);
}

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const HEX_ID_PATTERN = /^[0-9a-f]{16,64}$/i;
const ID_KEYS = new Set(["id", "trace", "session", "project_version"]);
const isIdKey = (key) => ID_KEYS.has(key) || /(^|_)id$/i.test(key);

// A raw identifier (a UUID anywhere, or a long hex ID in an ID field) is shown
// as a short ID with a copy button instead of the full text.
export function isRawIdValue(key, value) {
  if (typeof value !== "string") return false;
  return (
    UUID_PATTERN.test(value) || (isIdKey(key) && HEX_ID_PATTERN.test(value))
  );
}

export const shortId = (value) => value.replace(/-/g, "").slice(0, 8);
