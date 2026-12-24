// Display helpers for deployments: status words, times, digests.

export const BUSY_STATUSES = ["queued", "building", "deploying"];

export const isBusy = (status) => BUSY_STATUSES.includes(status);

/** What a deployment is after a delete that stopped half way (holdState.js). */
export const UNDELETED = "undeleted";
export const UNDELETED_LABEL = "Not fully deleted";

const STATUS_LABELS = {
  queued: "Queued",
  building: "Building",
  deploying: "Deploying",
  live: "Live",
  failed: "Failed",
  superseded: "Superseded",
  cancelled: "Cancelled",
  staged: "Staged",
  paused: "Paused",
  stopped: "Stopped",
  [UNDELETED]: UNDELETED_LABEL,
};

export const STOPPED_LABEL = "Stopped";
export const PAUSED_LABEL = "Paused";
// The list does not say whether a paused deployment is on its way down or up.
export const CHANGING_LABEL = "Updating";

export const statusLabel = (status, { stopped, paused } = {}) => {
  if (stopped) return STOPPED_LABEL;
  if (paused) return isBusy(status) ? CHANGING_LABEL : PAUSED_LABEL;
  return STATUS_LABELS[status] || "Unknown";
};

/**
 * A stopped or paused deployment keeps its status; its record (`stopped`,
 * `suspended`) says so.
 */
export const deploymentStatusLabel = (deployment) =>
  statusLabel(deployment?.status, {
    stopped: deployment?.stopped,
    paused: deployment?.suspended,
  });

const HEALTH_LABELS = {
  ok: "Healthy",
  starting: "Starting",
  draining: "Draining",
  unavailable: "Unhealthy",
  unreachable: "Unreachable",
};

export const healthLabel = (status) => HEALTH_LABELS[status] || "Unknown";

const ACTION_LABELS = {
  deploy: "Deploy",
  rollback: "Rollback",
  token_rotation: "Token rotation",
  restart: "Restart",
  promote: "Promotion",
  push: "Push to a registry",
  suspend: "Pause",
  unsuspend: "Start again",
};

export const actionLabel = (action) => ACTION_LABELS[action] || action;

// The server ends these with the outcome "live" as well, though no revision
// goes live by them.
const NOT_GOING_LIVE = new Set(["suspend", "push"]);

/** How a history entry ended: the server's own word, "live" only if it went live. */
export const outcomeLabel = ({ action, outcome }) =>
  outcome === "live" && NOT_GOING_LIVE.has(action) ? "done" : outcome;

/** "3 min ago", "in 2 h", "just now"; falls back to the date for old times. */
export function relativeTime(iso, now = Date.now()) {
  const at = Date.parse(iso);
  if (!Number.isFinite(at)) return "";
  const seconds = Math.round((now - at) / 1000);
  const abs = Math.abs(seconds);
  const unit = (value, word) =>
    seconds >= 0 ? `${value} ${word} ago` : `in ${value} ${word}`;
  if (abs < 45) return "just now";
  if (abs < 3600) return unit(Math.round(abs / 60), "min");
  if (abs < 86400) return unit(Math.round(abs / 3600), "h");
  if (abs < 7 * 86400) return unit(Math.round(abs / 86400), "d");
  return new Date(at).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

export function absoluteTime(iso) {
  const at = Date.parse(iso);
  if (!Number.isFinite(at)) return "";
  return new Date(at).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export const shortDigest = (hex) => (hex ? hex.slice(0, 12) : "");

/** "http://127.0.0.1:55408" -> "127.0.0.1:55408" */
export function displayUrl(url) {
  try {
    const parsed = new URL(url);
    return `${parsed.host}${parsed.pathname.replace(/\/$/, "")}`;
  } catch {
    return url || "";
  }
}

/** The revision record that is serving, if any. */
export const liveRevisionOf = (detail) =>
  detail?.liveRevision
    ? (detail.revisions || []).find(
        (r) => r.revision === detail.liveRevision,
      ) || null
    : null;
