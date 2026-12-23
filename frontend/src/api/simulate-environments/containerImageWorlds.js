import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

export const ACTIVE_IMAGE_WORLD_STORAGE_KEY =
  "futureagi.containerImageWorld.activeId";

export const CONTAINER_IMAGE_PURPOSES = Object.freeze([
  {
    id: "world",
    label: "Simulate the world this image serves",
    description:
      "Inspect tables, tools, and personal data to build a repeatable world environment.",
  },
  {
    id: "agent",
    label: "Test the agent in this image",
    description:
      "Detect the agent's HTTP or CLI invocation contract and input modality so scenarios run against it.",
  },
]);

export const CONTAINER_IMAGE_RUNTIMES = Object.freeze([
  {
    id: "auto",
    label: "Detect automatically",
  },
  {
    id: "postgres_rest",
    label: "Postgres database + REST API",
  },
  {
    id: "postgres_mcp",
    label: "Postgres database + MCP server",
  },
  {
    id: "mysql_rest",
    label: "MySQL database + REST API",
  },
  {
    id: "mysql_mcp",
    label: "MySQL database + MCP server",
  },
  {
    id: "sqlite_rest",
    label: "SQLite database + REST API",
  },
  {
    id: "sqlite_mcp",
    label: "SQLite database + MCP server",
  },
]);

export const PII_ACTION_OPTIONS = Object.freeze([
  {
    id: "replace_with_generated_data",
    label: "Replace with generated data",
  },
  {
    id: "drop_column",
    label: "Leave the column out",
  },
]);

export const INSPECTION_STAGES = Object.freeze([
  { id: "resolve_digest", label: "Resolve pinned digest" },
  { id: "verify_access", label: "Verify registry access" },
  { id: "detect_runtime", label: "Detect supported runtime" },
  { id: "inspect_schema", label: "Read schema, tools & personal data" },
]);

export const DEFAULT_NOT_READ_ITEMS = Object.freeze([
  {
    id: "raw_rows",
    label: "Table row values",
    detail: "Rows are counted for scale, never read, sampled, or stored.",
  },
  {
    id: "secrets",
    label: "Runtime secrets & environment variables",
    detail:
      "Inspection runs in a sealed cloud sandbox with no secrets injected and no host environment forwarded.",
  },
  {
    id: "network",
    label: "Live external services & network traffic",
    detail:
      "The image is never started; its files are copied out and read in a sealed sandbox.",
  },
  {
    id: "db_internals",
    label: "Database triggers, stored procedures & unindexed constraints",
    detail:
      "Only declared tables, columns, primary/foreign keys, and basic CHECK/ENUM constraints are inspected; triggers, stored procedures, and implicit constraints are not covered.",
  },
  {
    id: "runtime_routes",
    label: "Dynamic runtime routes, auth middleware & hidden business logic",
    detail:
      "Only declared OpenAPI/MCP tool schemas are read; dynamic routes, auth middleware outside the spec, and unexposed application side effects are not covered by this review.",
  },
]);

const RUNTIME_LABELS = Object.freeze({
  auto: "Detect automatically",
  postgres_rest: "Postgres database + REST API",
  "postgres-rest": "Postgres database + REST API",
  postgres_mcp: "Postgres database + MCP server",
  "postgres-mcp": "Postgres database + MCP server",
  mysql_rest: "MySQL database + REST API",
  "mysql-rest": "MySQL database + REST API",
  mysql_mcp: "MySQL database + MCP server",
  "mysql-mcp": "MySQL database + MCP server",
  sqlite_rest: "SQLite database + REST API",
  "sqlite-rest": "SQLite database + REST API",
  sqlite_mcp: "SQLite database + MCP server",
  "sqlite-mcp": "SQLite database + MCP server",
});

export const containerImageRuntimeLabel = (runtime) => {
  if (!runtime) return "";
  const key = String(runtime).trim();
  return RUNTIME_LABELS[key] || key;
};

export const extractImageDigest = (imageRef) => {
  if (!imageRef || typeof imageRef !== "string") return null;
  const idx = imageRef.indexOf("@sha256:");
  if (idx >= 0) return imageRef.slice(idx + 1).trim();
  if (imageRef.trim().startsWith("sha256:")) return imageRef.trim();
  return null;
};

export const shortImageDigest = (digestOrRef) => {
  const digest = extractImageDigest(digestOrRef) || digestOrRef;
  if (!digest || typeof digest !== "string") return "";
  if (digest.startsWith("sha256:") && digest.length > 19) {
    return `${digest.slice(0, 19)}…`;
  }
  return digest.length > 20 ? `${digest.slice(0, 20)}…` : digest;
};

export const formatInspectDate = (value) => {
  if (!value) return null;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value);
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  }).format(parsed);
};

export const normalizeContainerImage = (raw) => {
  if (!raw || typeof raw !== "object") return null;
  const imageRef = raw.image_ref || raw.imageRef || null;
  const digest =
    raw.digest ||
    raw.resolved_image_digest ||
    extractImageDigest(imageRef) ||
    null;
  const runtime = raw.runtime || null;
  const inspectedAt = raw.inspected_at || raw.inspectedAt || null;
  if (!imageRef && !digest && !runtime && !inspectedAt) return null;
  const normalized = { imageRef, digest, runtime, inspectedAt };
  const rawSources = raw.artifact_sources || raw.artifactSources || null;
  if (rawSources && typeof rawSources === "object") {
    normalized.artifactSources = {
      tables: rawSources.tables === "supplied" ? "supplied" : "image",
      tools: rawSources.tools === "supplied" ? "supplied" : "image",
    };
  }
  return normalized;
};

/** List container image world inspections for the active scope. */
export const listImageWorlds = async () =>
  (await axios.get(apiPath("/simulate/api/harness-image-worlds/"))).data;

/**
 * Inspect a digest-pinned container image in an isolated sandbox and read its
 * schema, tools, personal data columns, and foreign key relationships.
 *
 * Optional `registry_auth` ({ username, token }) is transmitted only when
 * supplied and must never be persisted by the client.
 */
export const inspectImageWorld = async ({
  image_ref,
  runtime,
  name,
  purpose,
  input_modality,
  registry_auth,
  openapi_spec,
  mcp_tools,
  schema_sql,
}) => {
  const payload = { image_ref, runtime };
  if (name) payload.name = name;
  if (purpose) payload.purpose = purpose;
  if (input_modality) payload.input_modality = input_modality;
  const token = registry_auth?.token?.trim();
  if (token) {
    payload.registry_auth = {
      username: registry_auth?.username?.trim() || "",
      token,
    };
  }
  if (openapi_spec != null && String(openapi_spec).trim()) {
    payload.openapi_spec = openapi_spec;
  }
  if (mcp_tools != null && String(mcp_tools).trim()) {
    payload.mcp_tools = mcp_tools;
  }
  if (schema_sql != null && String(schema_sql).trim()) {
    payload.schema_sql = schema_sql;
  }
  return (
    await axios.post(
      apiPath("/simulate/api/harness-image-worlds/inspect/"),
      payload,
    )
  ).data;
};

/** Fetch an inspected container image world by ID. */
export const getImageWorld = async (id) =>
  (
    await axios.get(
      apiPath("/simulate/api/harness-image-worlds/{id}/", { id }),
    )
  ).data;

/**
 * Mark a review section (tables, tools, personal_data, relationships) approved
 * and optionally update per-column personal data actions.
 */
export const reviewImageWorld = async (
  id,
  { section, approved, personal_data_actions },
) => {
  const payload = { section, approved };
  if (personal_data_actions && Object.keys(personal_data_actions).length > 0) {
    payload.personal_data_actions = personal_data_actions;
  }
  return (
    await axios.post(
      apiPath("/simulate/api/harness-image-worlds/{id}/review/", { id }),
      payload,
    )
  ).data;
};

/** Start a hosted environment design build from a reviewed container image inspection. */
export const buildImageWorld = async (
  id,
  { name, purpose, agent_contract, input_modality } = {},
) => {
  const payload = {};
  if (name) payload.name = name;
  if (purpose) payload.purpose = purpose;
  if (agent_contract) payload.agent_contract = agent_contract;
  if (input_modality) payload.input_modality = input_modality;
  return (
    await axios.post(
      apiPath("/simulate/api/harness-image-worlds/{id}/build/", { id }),
      payload,
    )
  ).data;
};
