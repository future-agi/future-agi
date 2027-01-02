import { relativeTime } from "src/sections/omega/deployments/lib/format";

export { relativeTime };

/** The protocol's four environments, always in this order. */
export const ENVIRONMENT_NAMES = ["local", "dev", "staging", "prod"];

export const AGENT_TYPES = ["workflow", "chat", "graph", "script", "other"];

export const ENVIRONMENT_STATUSES = [
  "live",
  "stopped",
  "deploying",
  "failed",
  "none",
];

const TYPE_LABELS = {
  workflow: "Workflow",
  chat: "Chat",
  graph: "Graph",
  script: "Script",
  other: "Other",
};

const STATUS_LABELS = {
  live: "Live",
  stopped: "Stopped",
  deploying: "Deploying",
  failed: "Failed",
  none: "None",
};

const ENV_SOURCE_LABELS = {
  hosted: "Hosted",
  "local-docker": "Local Docker",
  observe: "Observe",
};

export const typeLabel = (type) => TYPE_LABELS[type] || "Other";
export const statusLabel = (status) => STATUS_LABELS[status] || "None";
export const environmentSourceLabel = (source) =>
  ENV_SOURCE_LABELS[source] || "—";
export const sourceLabel = (source) =>
  source === "local" ? "Local" : "Hosted";

export const NO_OWNER = "No owner";
/** "Priya Shah"; a git owner carries its kind, "Ana Ruiz (git)"; null is "No owner". */
export function ownerLabel(owner) {
  if (!owner?.display) return NO_OWNER;
  return owner.kind === "git" ? `${owner.display} (git)` : owner.display;
}

/** The four environments in protocol order, whatever the answer's order. */
export function environmentsOf(agent) {
  const byName = new Map(
    (agent?.environments || []).map((env) => [env.name, env]),
  );
  return ENVIRONMENT_NAMES.map((name) => {
    const existing = byName.get(name);
    if (existing) {
      return {
        ...existing,
        observeProjectId:
          typeof existing.observeProjectId === "string"
            ? existing.observeProjectId
            : null,
      };
    }
    return {
      name,
      deployment: null,
      source: null,
      status: "none",
      observeProjectId: null,
    };
  });
}

const integer = new Intl.NumberFormat("en-US");
export const count = (value) =>
  Number.isFinite(value) ? integer.format(value) : "—";

/** "$3.42 est."; "—" when the server has no estimate. */
export function estimatedSpend(usd) {
  if (usd === null || usd === undefined || !Number.isFinite(usd)) return "—";
  const digits = usd > 0 && usd < 0.01 ? 4 : 2;
  return `$${usd.toFixed(digits)} est.`;
}

/**
 * Whether a spend figure can show for this agent. The hosted registry sends
 * none yet: a dash there would read as "nothing was spent".
 */
export const reportsSpend = (source, activity) =>
  source !== "hosted" || Number.isFinite(activity?.costUsd24h);

/** failed / runs as "1.5%"; "—" with no runs. */
export function failureRate(activity) {
  const runs = activity?.runs24h;
  const failed = activity?.failed24h;
  if (!Number.isFinite(runs) || runs <= 0 || !Number.isFinite(failed))
    return "—";
  const rate = (failed / runs) * 100;
  return `${rate >= 10 || rate === 0 ? rate.toFixed(0) : rate.toFixed(1)}%`;
}

/** "4 min ago"; "Never" for an agent that has not run. */
export function lastRun(iso, now = Date.now()) {
  return iso ? relativeTime(iso, now) || "—" : "Never";
}

/** Newest updatedAt first. */
export function newestFirst(a, b) {
  return (Date.parse(b.updatedAt) || 0) - (Date.parse(a.updatedAt) || 0);
}
