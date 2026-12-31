import { frameworkLabel } from "src/sections/common/agents/frameworkLabels";
import { isLiveKitProvider } from "src/api/agents/agentConstants";
import { TOOL_SHAPES_DOCS_HREF } from "src/sections/simulate/environments/workspace/workspace.constants";
import {
  humanize,
  isEnteredSource,
  sourceLabel,
} from "src/sections/common/agents/connectedAgentLabels";
import { chatTransportLabel } from "../../connect/chatTransport";
import { FLOW_NOT_DESCRIBED } from "./agentFlow";

export { TOOL_SHAPES_DOCS_HREF };

// Rows for the Definition cards. Each row is { label, value } or
// { label, items }; `mono` and `multiline` shape how the value reads.

const sentence = (word) => {
  const s = String(word).replace(/[_-]+/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1);
};

const join = (parts) => parts.filter((p) => p != null && p !== "").join(" · ");

const TYPE_LABELS = { voice: "Voice", text: "Chat", chat: "Chat" };

const TRACING = {
  traceai: "traceAI",
  opentelemetry: "OpenTelemetry",
  none: "None",
};

const pick = (...values) => values.find((v) => v != null && v !== "") ?? null;

/**
 * What the Definition cards read for one version: its own snapshot and, for
 * a code version, where it was read from (`source`) and what the SDK stored
 * (`stored`). Nothing is filled in from the agent's current values, so an
 * older version shows only what it had. Where the agent lives is the one
 * exception: the agent's source when the snapshot doesn't say.
 */
const livesIn = (agent, version, config) =>
  ["others", "http"].includes(config.provider) && isEnteredSource(agent.source)
    ? agent.source
    : pick(config.provider, version.source?.kind, agent.source);

export const factsOf = (agent = {}, version = {}, stored = null) => {
  const config = version.config ?? {};
  return {
    source: version.source ?? null,
    telephony: stored?.telephony ?? [],
    name: pick(config.agent_name),
    type: pick(stored?.type, config.agent_type),
    description: pick(config.description),
    languages: config.languages ?? [],
    inbound: pick(config.inbound),
    agentFirst: pick(config.target_speaks_first),
    contactNumber: pick(config.contact_number),
    model: pick(config.model, config.model_details?.model),
    chatTransport: version.chatTransport ?? null,
    provider: livesIn(agent, version, config),
    assistantId: pick(config.assistant_id),
    apiKey: version.apiKey ?? null,
    livekitUrl: config.livekit_url ?? null,
    livekitAgent: config.livekit_agent_name ?? null,
    livekitApiKey: config.livekit_api_key ?? null,
    maxConcurrency: config.livekit_max_concurrency ?? null,
  };
};

const rowsOf = (entries) =>
  entries.filter(
    (row) => row.items || row.flow || (row.value != null && row.value !== ""),
  );

/** Identity: name, type and languages. A hosted agent's prompt is under Configuration. */
export const identityRows = (facts) =>
  rowsOf([
    { label: "Name", value: facts.name },
    {
      label: "Type",
      value: facts.type
        ? TYPE_LABELS[facts.type] || humanize(facts.type)
        : null,
    },
    facts.languages.length
      ? { label: "Languages", items: facts.languages }
      : { label: "Languages", value: null },
  ]);

/** Source: where the agent lives and what we read it with. */
export const sourceRows = (facts, { isCode }) => {
  const rows = [
    {
      label: "Lives in",
      value: facts.provider ? sourceLabel(facts.provider) : null,
    },
  ];
  if (facts.chatTransport) {
    rows.push({
      label: "Transport",
      value: chatTransportLabel(facts.chatTransport),
    });
  }
  if (isCode) {
    const { repository, ref, commit_sha: sha, subfolder } = facts.source ?? {};
    rows.push(
      {
        label: "Repository",
        value: repository ? repository.replace(/^https?:\/\//, "") : null,
        mono: true,
      },
      { label: "Branch", value: ref, mono: true },
      { label: "Folder", value: subfolder, mono: true },
      { label: "Commit", value: sha ? sha.slice(0, 7) : null, mono: true },
    );
  } else {
    rows.push(
      { label: "Assistant ID", value: facts.assistantId, mono: true },
      {
        label: "API key",
        value: facts.apiKey ?? "Not saved",
        mono: facts.apiKey != null,
      },
    );
  }
  if (isLiveKitProvider(facts.provider)) {
    rows.push(
      { label: "LiveKit URL", value: facts.livekitUrl, mono: true },
      { label: "LiveKit agent", value: facts.livekitAgent, mono: true },
      { label: "LiveKit API key", value: facts.livekitApiKey, mono: true },
    );
  }
  return rowsOf(rows);
};

/** Reach: how a conversation gets to the agent and who opens it. */
export const reachRows = (facts) => {
  const rows = [];
  const opener = (agentWord, otherWord) =>
    facts.agentFirst === true
      ? `${agentWord} first`
      : facts.agentFirst === false
        ? `${otherWord} first`
        : null;
  // A code agent's numbers are what the SDK found in its telephony setup;
  // a hosted agent's is the one saved with it.
  const numbers = facts.telephony.length
    ? facts.telephony.map((t) => t.number).filter(Boolean)
    : [facts.contactNumber].filter(Boolean);
  if (facts.type === "voice") {
    rows.push(
      {
        label: "Voice",
        value: join([
          numbers.length ? "Phone call" : "Web call",
          facts.provider !== "phone" && typeof facts.inbound === "boolean"
            ? facts.inbound
              ? "inbound"
              : "outbound"
            : null,
          opener("agent speaks", "caller speaks"),
        ]),
      },
      numbers.length > 1
        ? { label: "Phone numbers", items: numbers, mono: true }
        : { label: "Phone number", value: numbers[0] ?? null, mono: true },
    );
  } else if (facts.type) {
    rows.push({
      label: "Chat",
      value: join([
        typeof facts.inbound === "boolean"
          ? facts.inbound
            ? "Inbound"
            : "Outbound"
          : null,
        opener("agent writes", "user writes"),
      ]),
    });
  }
  if (facts.maxConcurrency != null) {
    const n = Number(facts.maxConcurrency);
    rows.push({
      label: "At once",
      value: `Up to ${n} conversation${n === 1 ? "" : "s"}`,
    });
  }
  return rowsOf(rows);
};

/** Configuration of a hosted agent: the model and the prompt it runs with. */
export const hostedConfigurationRows = (facts) =>
  rowsOf([
    { label: "Model", value: facts.model },
    { label: "Prompt", value: facts.description, multiline: true },
  ]);

const hasConfiguredEnvName = (configuredEnvNames, setting) => {
  if (!setting || !configuredEnvNames) return false;
  for (const name of configuredEnvNames) {
    if (name === setting) return true;
  }
  return false;
};

/**
 * The Model row. When the code reads its model from a setting, the customer
 * sets that setting, so the name in the code is only its default: the row
 * says which setting sets the model and where the code reads it, notes when
 * that exact setting is configured in the version's env values, and never
 * shows the default as the model in use. Any other row shows the model as the
 * reading stored it, under "Model" as before: a reading with no setting may be
 * one stored before settings were recorded, so it can't be said to name the
 * model in use or claim an override from unrelated environment variables.
 */
const modelRow = ({ kind, model, extension }, configuredEnvNames = null) => {
  const tuning = model
    ? [
        model.temperature != null ? `temperature ${model.temperature}` : null,
        model.max_tokens != null ? `max ${model.max_tokens} tokens` : null,
      ]
    : [];
  const source = kind === "source" ? extension?.model_source : null;
  if (source?.setting) {
    const configured = hasConfiguredEnvName(configuredEnvNames, source.setting);
    const where = source.path
      ? ` in ${source.path}${source.line != null ? `:${source.line}` : ""}`
      : "";
    const setBy = `Set by ${source.setting}${where}`;
    const detail = configured
      ? model?.name
        ? `${setBy} (configured in env · default ${model.name})`
        : `${setBy} (configured in env)`
      : model?.name
        ? `${setBy} (default ${model.name})`
        : setBy;
    return {
      label: "Model",
      value: join([detail, ...tuning]),
    };
  }
  return {
    label: "Model",
    value: model ? join([model.name, ...tuning]) : null,
  };
};

/**
 * The Tracing library row reflects the code reading. Only when no library was
 * detected and the linked Observe project has received traces do we append a
 * live hint alongside "None".
 */
const tracingLibraryValue = (instrumentation, observeProject) => {
  const detected = TRACING[instrumentation] ?? humanize(instrumentation);
  if (
    (instrumentation == null || instrumentation === "none") &&
    observeProject?.hasTraces === true
  ) {
    return observeProject.name
      ? `None · traces received in ${observeProject.name}`
      : "None · traces received in Observe";
  }
  return detected;
};

const toolBindingFlags = (agent) => {
  const entries = agent?.extension?.tool_binding?.tools;
  if (!Array.isArray(entries)) return {};
  const flags = {};
  for (const entry of entries) {
    if (
      entry &&
      typeof entry.name === "string" &&
      typeof entry.binding === "string" &&
      entry.binding &&
      entry.binding !== "bound"
    ) {
      flags[entry.name] = entry;
    }
  }
  return flags;
};

const toolsRowOf = (agent) => {
  const flags = toolBindingFlags(agent);
  const row = {
    label: `Tools · ${(agent.tools ?? []).length}`,
    items: (agent.tools ?? []).map((t) => t.name),
    mono: true,
  };
  if (Object.keys(flags).length > 0) {
    row.flags = flags;
  }
  return row;
};

/** What the SDK stored for a code agent version (the stored Agent). A part the code doesn't describe is left out. */
export const storedAgentRows = (
  { agent },
  { observeProject = null, configuredEnvNames = null } = {},
) => {
  const { voice, provider_ref: ref } = agent;
  const behaviour = (agent.behaviour ?? []).filter(Boolean);
  const gaps = (agent.gaps ?? []).filter(
    (gap) => behaviour.length < 2 || gap !== FLOW_NOT_DESCRIBED,
  );
  const rows = [
    { label: "Kind", value: humanize(agent.kind) },
    { label: "Type", value: humanize(agent.type) },
    {
      label: "Framework",
      value: agent.extension?.framework
        ? frameworkLabel(agent.extension.framework)
        : null,
    },
  ];
  if (ref) {
    rows.push({
      label: "Provider",
      value: join([sourceLabel(ref.provider), ref.id, ref.version]),
    });
  }
  rows.push(
    modelRow(agent, configuredEnvNames),
    {
      label: "Voice",
      value: voice
        ? join([
            voice.voice_id,
            voice.provider,
            voice.language,
            voice.speed != null ? `speed ${voice.speed}` : null,
          ])
        : null,
    },
    behaviour.length > 1
      ? {
          label: `Agents · ${behaviour.length}`,
          flow: {
            behaviour,
            gaps: agent.gaps ?? [],
            flowEntry: agent.flow_entry,
          },
        }
      : {
          label: "Prompt",
          value: behaviour[0]?.instructions || null,
          multiline: true,
        },
    toolsRowOf(agent),
    agent.telephony?.length
      ? {
          label: "Telephony",
          items: agent.telephony.map((t) => join([t.number, t.provider])),
        }
      : { label: "Telephony", value: null },
    {
      label: "Tracing library",
      value: tracingLibraryValue(agent.instrumentation, observeProject),
    },
    gaps.length
      ? { label: "Gaps", items: gaps.map(sentence) }
      : { label: "Gaps", value: "None" },
  );
  return rowsOf(rows);
};
