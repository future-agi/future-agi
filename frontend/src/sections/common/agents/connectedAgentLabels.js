import { getChipConfig } from "src/components/scenarios/CustomCellRenderers/ChipCellRenderer";
import { isLiveKitProvider } from "src/api/agents/agentConstants";

// Cell text for the Connected agents table. Known values get their proper
// spelling; anything else the API sends is shown humanised, never dropped.

const EMPTY = "—";

const MODALITY_LABELS = { text: "Chat" };

const SOURCE_LABELS = {
  github: "GitHub",
  archive: "Upload",
  livekit: "LiveKit",
  vapi: "Vapi",
  retell: "Retell",
  bland: "Bland.ai",
  eleven_labs: "ElevenLabs",
  phone: "Phone",
  chat_endpoint: "Chat endpoint",
};

const enumField = (id, label, labels) => ({
  id,
  label,
  type: "enum",
  multiple: true,
  options: Object.entries(labels).map(([value, text]) => ({
    value,
    label: text,
  })),
  operators: ["in"],
});

export const CONNECTED_AGENT_FILTER_FIELDS = [
  enumField("agent_type", "Type", { voice: "Voice", text: "Chat" }),
  enumField("source", "Source", SOURCE_LABELS),
  enumField("environments", "Environments", {
    with: "In an environment",
    without: "No environment yet",
  }),
  enumField("observe", "Tracing project", {
    linked: "Linked",
    not_linked: "Not linked",
  }),
];

const FILTER_IDS = CONNECTED_AGENT_FILTER_FIELDS.map((field) => field.id);

export const filtersToRows = (filters) =>
  FILTER_IDS.filter((id) => filters?.[id]?.length).map((id) => ({
    field: id,
    fieldType: "string",
    operator: "in",
    value: filters[id],
  }));

export const rowsToFilters = (rows) => {
  const result = {};
  (rows || []).forEach((row) => {
    if (!FILTER_IDS.includes(row.field)) return;
    const values = [].concat(row.value ?? []).filter((v) => v !== "");
    if (!values.length) return;
    result[row.field] = [...new Set([...(result[row.field] ?? []), ...values])];
  });
  return Object.keys(result).length ? result : null;
};

export const humanize = (value) =>
  String(value)
    .split(/[_-]+/)
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");

export const modalityLabel = ({ modality, direction }) => {
  if (!modality) return EMPTY;
  const label = MODALITY_LABELS[modality] || humanize(modality);
  return direction ? `${label} · ${humanize(direction)}` : label;
};

// The icon the old Agent Definition list showed for the same modality.
const MODALITY_ICON_KEYS = { voice: "voice", text: "chat", chat: "chat" };
/** @param {{ modality?: string | null, direction?: string | null }} agent */
export const modalityIcon = ({ modality, direction }) => {
  const key = MODALITY_ICON_KEYS[modality];
  if (!key) return null;
  return getChipConfig(direction ? `${key}_${direction}` : key).icon ?? null;
};

export const sourceLabel = (source) =>
  source
    ? SOURCE_LABELS[isLiveKitProvider(source) ? "livekit" : source] ||
      humanize(source)
    : EMPTY;

export const isProviderSource = (source) =>
  source === "vapi" || source === "retell";

export const isEnteredSource = (source) =>
  source === "phone" || source === "chat_endpoint";

export const isPlatformSource = (source) =>
  isProviderSource(source) || source === "phone" || isLiveKitProvider(source);

export const tracingProjectLabel = ({ observeProject, source }) => {
  if (source === "phone") return { text: EMPTY, id: null, empty: true };
  return observeProject?.id && observeProject?.name
    ? { text: observeProject.name, id: observeProject.id, empty: false }
    : { text: "Not linked", id: null, empty: true };
};

// `environments` holds at most five; `environmentCount` is the true total.
export const usedInLabel = ({ environments, environmentCount }) => {
  if (!environmentCount) return { text: "No environments yet", empty: true };
  if (environmentCount === 1) {
    return { text: environments?.[0]?.name || "1 environment", empty: false };
  }
  return { text: `${environmentCount} environments`, empty: false };
};

const agentsCount = (count) => `${count} agent${count === 1 ? "" : "s"}`;

// Whether the server keeps the agent on delete: something tests it, even what its
// row doesn't count.
export const isTestedByEnvironment = (agent) => !!agent.testedByEnvironment;

// An agent its row counts none for is still held by at least one.
const usedIn = (agents) =>
  agents.reduce(
    (sum, agent) => sum + Math.max(agent.environmentCount ?? 1, 1),
    0,
  ) === 1
    ? "an environment"
    : "environments";

const keptSentence = (agents) =>
  `${agentNames(agents)} ${agents.length === 1 ? "is" : "are"} still used in ${usedIn(
    agents,
  )}, so ${agents.length === 1 ? "it was" : "they were"} kept.`;

export const deleteResultMessage = (deleted, skipped = []) =>
  skipped.length
    ? `${agentsCount(deleted)} deleted. ${keptSentence(skipped)}`
    : `${agentsCount(deleted)} deleted.`;

export const agentNames = (agents) => {
  const names = agents.map((agent) => agent.name);
  if (names.length > 3) {
    return `${names.slice(0, 2).join(", ")} and ${names.length - 2} more`;
  }
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
};

export const deleteConfirmText = (agents, kept = []) => {
  const deletes = `This deletes ${agentNames(agents)} with all ${
    agents.length === 1 ? "its" : "their"
  } versions.`;
  if (!kept.length) return deletes;
  return `${deletes} ${agentNames(kept)} ${
    kept.length === 1 ? "is" : "are"
  } still used in ${usedIn(kept)} and ${kept.length === 1 ? "stays" : "stay"}.`;
};

// It asks the user to delete environments only when every row counts what holds it.
export const deleteBlockedReason = (agents) => {
  const used = `${agentNames(agents)} ${agents.length === 1 ? "is" : "are"} still used in ${usedIn(
    agents,
  )}`;
  return agents.every((agent) => agent.environmentCount > 0)
    ? `${used}. Delete those environments first.`
    : `${used}, so ${agents.length === 1 ? "it" : "they"} can't be deleted.`;
};

export const versionsParts = ({ latestLabel, versionCount }) => {
  if (!latestLabel) return { version: "", rest: EMPTY };
  return {
    version: latestLabel,
    rest: ` · ${versionCount} total`,
  };
};
