import { UNDELETED_LABEL } from "./format";
import { holdOf, mayBeGone, restsAtZero, startWaitOf } from "./holdState";

// Honest lifecycle, readiness, health-probe, and endpoint URL derivation for
// Deployment detail views (DeploymentDetailPage + DeploymentLiveWorkspace).

export const MISSING_ENDPOINT_URL_COPY =
  "URL appears when the first revision is serving";
/** For an agent that served before and is down now. */
export const NO_ENDPOINT_URL_NOW_COPY = "No URL until it runs again";

// What the server calls a replica that answers calls: "serving", and "cold",
// which takes no new threads but still answers the ones it holds. The other
// words come from older replies.
const READY_REPLICA_STATES = new Set([
  "serving",
  "cold",
  "live",
  "ready",
  "running",
  "healthy",
]);
// Replicas nobody expects to answer: a slot above the need, or one going away.
const RESTING_REPLICA_STATES = new Set(["stopped", "draining"]);
const BUSY_LABELS = {
  queued: "Queued",
  building: "Building",
  deploying: "Deploying",
};
const LIVE_STATUSES = new Set(["live", "running"]);
const FAILED_STATUSES = new Set(["failed", "error"]);
const CANCELLED = "cancelled";
const HEALTHY_PROBE_STATES = new Set(["ok", "healthy"]);
const UNHEALTHY_PROBE_STATES = new Set([
  "unavailable",
  "unhealthy",
  "error",
  "failed",
]);

// What keeps the agent from answering, in one word (holdState.js).
export const HOLD_LABELS = {
  closing: "Stopping",
  idle: "Not running",
  paused: "Paused",
  pausing: "Pausing",
  starting: "Starting again",
  stopped: "Stopped",
  deleting: "Deleting",
  undeleted: UNDELETED_LABEL,
};
const HOLD_ROLES = { pausing: "info", starting: "info", undeleted: "danger" };

/** Down, and the server starts it again by itself: no failure, and not live. */
export const WAITING_LABEL = "Waiting to start";

const ROLE_TO_MUI_COLOR = {
  success: "success",
  danger: "error",
  warning: "warning",
  info: "info",
  neutral: "default",
};

const lower = (value) =>
  String(value ?? "")
    .trim()
    .toLowerCase();

const replicaState = (replica) => lower(replica?.state || replica?.status);

/** The server took a stop, and a container of it may still answer for a moment. */
export const isClosing = (deployment) =>
  holdOf(deployment)?.kind === "stopped" &&
  deployment.stopped?.closing === true;

/** The word and the colour of such a stop, else null. */
export const closingStatusOf = (deployment) =>
  isClosing(deployment) ? { label: HOLD_LABELS.closing, role: "info" } : null;

/**
 * Whether a revision serves. The server refuses calls to a deployment that is
 * held or down (holdState.js) and keeps `liveRevision` as the one to start again,
 * also when a delete that failed may have removed it.
 * Otherwise that field is its own answer; only a reply without it is judged by
 * its status word.
 */
function hasServingRevision(deployment) {
  if (holdOf(deployment) || startWaitOf(deployment) || mayBeGone(deployment))
    return false;
  const live = deployment?.liveRevision;
  return live === undefined
    ? LIVE_STATUSES.has(lower(deployment?.status))
    : Number.isSafeInteger(live) && live >= 1;
}

/** The number of the revision that serves, or null when nothing does. */
export function servingRevision(deployment) {
  if (!hasServingRevision(deployment)) return null;
  return deployment.liveRevision ?? deployment.revision ?? null;
}

/**
 * Scaled to zero on purpose: the minimum is 0 and every replica is stopped or
 * on its way there. The next call starts one, so this is not an outage.
 */
export function isAsleep(deployment) {
  return hasServingRevision(deployment) && restsAtZero(deployment);
}

/**
 * What became of the start that a call to a sleeping agent asked for: "waking"
 * or "failed" while no replica answers, else null. After a change that failed,
 * a replica that was down by then is that change's.
 */
function wakeOf(deployment, states, ready) {
  if (deployment?.scale?.min !== 0 || ready > 0) return null;
  if (states.includes("starting")) return "waking";
  if (!states.includes("failed")) return null;
  if (!FAILED_STATUSES.has(lower(deployment.status))) return "failed";
  const ended = Date.parse(deployment.operation?.endedAt);
  return deployment.replicas.some(
    ({ since }, index) =>
      states[index] === "failed" && Date.parse(since) > ended,
  )
    ? "failed"
    : null;
}

/**
 * Normalize replica readiness counts without inventing 0/0 when the server
 * has not reported replica fields.
 */
export function normalizeReplicaCounts(deployment) {
  const rawReplicas = deployment?.replicas;
  const hasExplicitReady =
    typeof deployment?.readyReplicas === "number" &&
    Number.isFinite(deployment.readyReplicas);

  if (Array.isArray(rawReplicas)) {
    if (isAsleep(deployment)) {
      return { ready: 0, total: 0, known: true, asleep: true };
    }
    const states = rawReplicas.map(replicaState);
    const ready = hasExplicitReady
      ? deployment.readyReplicas
      : states.filter((state) => READY_REPLICA_STATES.has(state)).length;
    // The server lists every slot it has ever used. A resting one counts as
    // missing only while fewer than the set minimum are up.
    const minimum = Number.isSafeInteger(deployment?.scale?.min)
      ? deployment.scale.min
      : rawReplicas.length;
    const active = states.filter(
      (state) => !RESTING_REPLICA_STATES.has(state),
    ).length;
    const wake = wakeOf(deployment, states, ready);
    return {
      ready,
      total: Math.max(active, minimum, ready),
      known: true,
      ...(wake ? { wake } : {}),
    };
  }

  if (typeof rawReplicas === "number" && Number.isFinite(rawReplicas)) {
    const total = Math.max(0, Math.trunc(rawReplicas));
    if (hasExplicitReady) {
      return {
        ready: Math.max(0, Math.trunc(deployment.readyReplicas)),
        total,
        known: true,
      };
    }
    if (total === 0) {
      return { ready: 0, total: 0, known: true };
    }
    return { ready: null, total, known: false };
  }

  if (hasExplicitReady) {
    const ready = Math.max(0, Math.trunc(deployment.readyReplicas));
    return { ready, total: ready, known: true };
  }

  return { ready: null, total: null, known: false };
}

/**
 * The counts, and `silent` when they are not to be believed: the server calls a
 * replica "serving" also while a restart replaces it and nothing answers.
 */
function countedReplicas(deployment, health) {
  const replicas = normalizeReplicaCounts(deployment);
  return health.state === "unreachable" && replicas.ready > 0
    ? { ...replicas, silent: true }
    : replicas;
}

export function formatReplicaSummary(replicas) {
  if (replicas?.asleep) return "Asleep";
  if (replicas?.silent)
    return replicas.total === 1 ? "1 replica" : `${replicas.total} replicas`;
  if (replicas?.known) {
    return `${replicas.ready}/${replicas.total} ready`;
  }
  if (typeof replicas?.total === "number") {
    return `—/${replicas.total} ready`;
  }
  return "Replicas unknown";
}

/**
 * Returns ONLY the real server-provided deployment URL, never a fabricated
 * hostname such as https://<name>.agents.futureagi.com.
 */
export function resolveEndpointUrl(deployment) {
  return typeof deployment?.url === "string" && deployment.url.trim()
    ? deployment.url.trim()
    : "";
}

/**
 * Resolves health ONLY from an explicit server/probe health signal.
 * Absent probe data is always "unknown", never "healthy". The deployment's
 * answer carries a check too, and the page asks for it more often: the later
 * of the two counts.
 */
export function resolveHealthProbe(deployment, healthQueryData = null) {
  const recorded = deployment?.health;
  const asked =
    healthQueryData &&
    typeof healthQueryData === "object" &&
    "health" in healthQueryData
      ? healthQueryData.health
      : healthQueryData ?? recorded ?? null;
  const probe =
    Date.parse(recorded?.checkedAt) > Date.parse(asked?.checkedAt)
      ? recorded
      : asked;

  const rawSignal = String(
    probe?.status ||
      (typeof deployment?.healthStatus === "string"
        ? deployment.healthStatus
        : ""),
  )
    .trim()
    .toLowerCase();

  if (!rawSignal) {
    return { state: "unknown", label: "Unknown", role: "neutral" };
  }
  if (HEALTHY_PROBE_STATES.has(rawSignal)) {
    return { state: "healthy", label: "Healthy", role: "success" };
  }
  if (UNHEALTHY_PROBE_STATES.has(rawSignal)) {
    return { state: "unhealthy", label: "Unhealthy", role: "danger" };
  }
  if (rawSignal === "degraded") {
    return { state: "degraded", label: "Degraded", role: "warning" };
  }
  if (rawSignal === "draining") {
    return { state: "draining", label: "Draining", role: "warning" };
  }
  if (rawSignal === "unreachable") {
    return { state: "unreachable", label: "Unreachable", role: "warning" };
  }
  if (rawSignal === "starting") {
    return { state: "starting", label: "Starting", role: "info" };
  }
  return { state: "unknown", label: "Unknown", role: "neutral" };
}

const OPERATION_WORDS = {
  deploy: "deploy",
  redeploy: "deploy",
  rollback: "rollback",
  restart: "restart",
  token_rotation: "restart",
  suspend: "pause",
  unsuspend: "start again",
};
const RUNNING_OPERATIONS = {
  rollback: "Rolling back",
  restart: "Restarting",
  token_rotation: "Restarting with the new token",
  push: "Pushing to a registry",
};

/**
 * What the last operation was: "deploy", "rollback", "restart", "pause",
 * "start again", or "change" for any other. Where a list row does not name it,
 * a revision newer than the live one is a deploy that never came up.
 */
function operationWord({ operation, revision, liveRevision }) {
  if (operation?.action) return OPERATION_WORDS[operation.action] || "change";
  return revision > (liveRevision ?? 0) ? "deploy" : "change";
}

/** The server keeps the status "failed" for a cancelled change and says so here. */
const lastOutcome = (deployment) =>
  lower(deployment?.latestOutcome) === CANCELLED ? CANCELLED : "failed";

/**
 * The last operation, when it failed or was cancelled (`outcome`): what it
 * was, on which revision, and the server's own reason. Null while the last
 * operation is fine.
 */
export function lastFailureOf(deployment) {
  if (!FAILED_STATUSES.has(lower(deployment?.status))) return null;
  const { operation } = deployment;
  const revision =
    deployment.failedRevision?.revision ??
    operation?.revision ??
    deployment.revision ??
    null;
  const record = (deployment.revisions || []).find(
    (item) => item.revision === revision,
  );
  return {
    outcome: lastOutcome(deployment),
    word: operationWord(deployment),
    revision,
    reason: operation?.message || deployment.message || record?.message || null,
    at: operation?.endedAt || deployment.updatedAt || null,
  };
}

/** The server refuses every call from outside, as a person asked it to. */
export const inMaintenance = (deployment) =>
  deployment.maintenance?.enabled === true;

/** The label and colour of a deployment that has a revision serving. */
function servingStatus(deployment, normalizedStatus, health, replicas) {
  const failed = FAILED_STATUSES.has(normalizedStatus)
    ? `last ${operationWord(deployment)} ${lastOutcome(deployment)}`
    : null;
  const doing =
    BUSY_LABELS[normalizedStatus] &&
    (RUNNING_OPERATIONS[deployment.operation?.action] ||
      `Update ${normalizedStatus}`);
  // What else goes on beside a state that comes first.
  const beside = failed ? `, ${failed}` : "";
  const also = doing ? ` · ${doing}` : beside;
  const unhealthy = health.state === "unhealthy";
  // Every call from outside is refused, however well the agent runs.
  if (inMaintenance(deployment))
    return {
      label: `Live${unhealthy ? " · Unhealthy" : ""} · Maintenance mode${also}`,
      role: unhealthy ? "danger" : "warning",
      canServe: true,
    };
  if (replicas.asleep) {
    if (doing)
      return { label: `Asleep · ${doing}`, role: "info", canServe: true };
    return failed
      ? { label: `Asleep, ${failed}`, role: "warning", canServe: true }
      : { label: "Asleep", role: "neutral", canServe: true };
  }
  // A running change starts containers of its own: that is not a wake.
  if (replicas.wake && !doing) {
    return replicas.wake === "waking"
      ? { label: `Waking${also}`, role: "info", canServe: false }
      : { label: `Did not wake${also}`, role: "warning", canServe: false };
  }
  if (unhealthy) {
    return {
      label: `Live · Unhealthy${also}`,
      role: "danger",
      canServe: true,
    };
  }
  if (replicas.known && replicas.ready === 0) {
    return replicas.total > 0
      ? {
          label: `Live · 0/${replicas.total} ready${also}`,
          role: "warning",
          canServe: false,
        }
      : { label: "Live · 0/0 ready", role: "neutral", canServe: true };
  }
  if (["degraded", "draining", "unreachable"].includes(health.state)) {
    return {
      label: `Live · ${health.label}${also}`,
      role: "warning",
      canServe: true,
    };
  }
  // The older revision keeps serving while a new one comes up, and after a
  // new one failed.
  if (doing) {
    return { label: `Live · ${doing}`, role: "info", canServe: true };
  }
  if (failed) {
    return { label: `Live, ${failed}`, role: "warning", canServe: true };
  }
  if (health.state === "starting") {
    return { label: "Live · Starting", role: "info", canServe: false };
  }
  if (replicas.known && replicas.ready < replicas.total) {
    return {
      label: `Live · ${replicas.ready}/${replicas.total} ready`,
      role: "warning",
      canServe: true,
    };
  }
  return health.state === "healthy"
    ? { label: "Live · Healthy", role: "success", canServe: true }
    : { label: "Live · Health unknown", role: "info", canServe: true };
}

/** The label of a deployment with nothing serving: never "Live". */
function idleStatus(deployment, rawStatus, normalizedStatus) {
  if (mayBeGone(deployment)) {
    const doing =
      BUSY_LABELS[normalizedStatus] &&
      RUNNING_OPERATIONS[deployment.operation?.action];
    // The server's check also finds nothing while an agent that always runs
    // is replaced.
    if (doing)
      return {
        label: restsAtZero(deployment) ? `Asleep · ${doing}` : doing,
        role: "info",
      };
    if (!BUSY_LABELS[normalizedStatus])
      return {
        label: `Asleep, may not start${inMaintenance(deployment) ? " · Maintenance mode" : ""}`,
        role: "warning",
      };
  }
  if (!rawStatus) return { label: "Unknown", role: "neutral" };
  if (FAILED_STATUSES.has(normalizedStatus)) {
    return lastOutcome(deployment) === CANCELLED
      ? { label: "Cancelled", role: "neutral" }
      : { label: "Failed", role: "danger" };
  }
  if (BUSY_LABELS[normalizedStatus]) {
    return {
      label: BUSY_LABELS[normalizedStatus],
      role: normalizedStatus === "queued" ? "neutral" : "info",
    };
  }
  if (LIVE_STATUSES.has(normalizedStatus)) {
    return { label: "Nothing is live", role: "neutral" };
  }
  return {
    label: `${rawStatus[0].toUpperCase()}${rawStatus.slice(1)}`,
    role: "neutral",
  };
}

/**
 * Derives lifecycle status, readiness, probe health and semantic role.
 * `canServe` says whether a call can be answered now.
 */
export function deriveDeploymentStatus(deployment, healthQueryData = null) {
  const endpointUrl = resolveEndpointUrl(deployment);
  const health = resolveHealthProbe(deployment, healthQueryData);
  const replicas = countedReplicas(deployment, health);
  const rawStatus =
    typeof deployment?.status === "string" ? deployment.status.trim() : "";
  const normalizedStatus = rawStatus.toLowerCase();
  const hold = holdOf(deployment)?.kind ?? null;
  const isWaiting = Boolean(startWaitOf(deployment));
  const isLive = hasServingRevision(deployment);

  let status;
  if (hold)
    status = {
      label: HOLD_LABELS[hold],
      role: HOLD_ROLES[hold] ?? "neutral",
    };
  else if (isWaiting) status = { label: WAITING_LABEL, role: "warning" };
  else if (isLive)
    status = servingStatus(deployment, normalizedStatus, health, replicas);
  else status = idleStatus(deployment, rawStatus, normalizedStatus);

  const {
    label,
    role,
    canServe = false,
  } = closingStatusOf(deployment) ?? status;
  return {
    label,
    role,
    muiColor: ROLE_TO_MUI_COLOR[role] || "default",
    isLive,
    hold,
    isStopped: hold === "stopped",
    isWaiting,
    servingRevision: servingRevision(deployment),
    canServe,
    canTest: Boolean(endpointUrl) && canServe,
    endpointUrl,
    replicas,
    health,
  };
}

/**
 * What the list says about one deployment when its status word alone would be
 * wrong, or null when the word is right. A row has no health probe, so this
 * never claims "Healthy". A running change has the words of the page. The chip
 * itself has the word for one that is paused or stopped.
 */
export function listStatusOf(deployment) {
  const { label, role, isLive, isWaiting, hold, replicas } =
    deriveDeploymentStatus(deployment);
  if (hold)
    return isClosing(deployment) || hold === "pausing" || hold === "starting"
      ? { label, role }
      : null;
  if (isWaiting) return { label, role };
  const status = lower(deployment?.status);
  const failed = FAILED_STATUSES.has(status);
  const noneReady =
    replicas.known && replicas.ready === 0 && replicas.total > 0;
  const wordIsWrong = isLive
    ? replicas.asleep ||
      failed ||
      noneReady ||
      BUSY_LABELS[status] ||
      inMaintenance(deployment)
    : status === "live" ||
      mayBeGone(deployment) ||
      (failed && lastOutcome(deployment) === CANCELLED);
  return wordIsWrong ? { label, role } : null;
}
