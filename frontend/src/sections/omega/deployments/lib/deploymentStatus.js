import { UNDELETED_LABEL } from "./format";
import { holdOf } from "./holdState";

// Honest lifecycle, readiness, health-probe, and endpoint URL derivation for
// Deployment detail views (DeploymentDetailPage + DeploymentLiveWorkspace).

export const MISSING_ENDPOINT_URL_COPY =
  "URL appears when the first revision is serving";

const READY_REPLICA_STATES = new Set(["live", "ready", "running", "healthy"]);
const HEALTHY_PROBE_STATES = new Set(["ok", "healthy"]);
const UNHEALTHY_PROBE_STATES = new Set([
  "unavailable",
  "unhealthy",
  "error",
  "failed",
]);

// What keeps the agent from answering, in one word (holdState.js).
const HOLD_LABELS = {
  paused: "Paused",
  pausing: "Pausing",
  starting: "Starting again",
  stopped: "Stopped",
  deleting: "Deleting",
  undeleted: UNDELETED_LABEL,
};
const HOLD_ROLES = { pausing: "info", starting: "info", undeleted: "danger" };

const ROLE_TO_MUI_COLOR = {
  success: "success",
  danger: "error",
  warning: "warning",
  info: "info",
  neutral: "default",
};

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
    const total = rawReplicas.length;
    const ready = hasExplicitReady
      ? deployment.readyReplicas
      : rawReplicas.filter((r) =>
          READY_REPLICA_STATES.has(
            String(r?.state || r?.status || "")
              .trim()
              .toLowerCase(),
          ),
        ).length;
    return { ready, total, known: true };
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

export function formatReplicaSummary(replicas) {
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
 * Absent probe data is always "unknown", never "healthy".
 */
export function resolveHealthProbe(deployment, healthQueryData = null) {
  const probe =
    healthQueryData && typeof healthQueryData === "object" && "health" in healthQueryData
      ? healthQueryData.health
      : healthQueryData ?? deployment?.health ?? null;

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

/**
 * Derives lifecycle status, readiness, probe health, semantic role, and
 * whether endpoint testing is permitted.
 */
export function deriveDeploymentStatus(deployment, healthQueryData = null) {
  const endpointUrl = resolveEndpointUrl(deployment);
  const replicas = normalizeReplicaCounts(deployment);
  const health = resolveHealthProbe(deployment, healthQueryData);
  const rawStatus =
    typeof deployment?.status === "string" ? deployment.status.trim() : "";
  const normalizedStatus = rawStatus.toLowerCase();
  const hold = holdOf(deployment)?.kind ?? null;
  const isStopped = hold === "stopped";
  const isLive =
    !hold &&
    (normalizedStatus === "live" || normalizedStatus === "running");

  let label = "Unknown";
  let role = "neutral";
  let canServe = false;

  if (hold) {
    label = HOLD_LABELS[hold];
    role = HOLD_ROLES[hold] ?? "neutral";
    canServe = false;
  } else if (!rawStatus) {
    label = "Unknown";
    role = "neutral";
    canServe = false;
  } else if (normalizedStatus === "failed" || normalizedStatus === "error") {
    label = "Failed";
    role = "danger";
    canServe = false;
  } else if (normalizedStatus === "queued") {
    label = "Queued";
    role = "neutral";
    canServe = false;
  } else if (normalizedStatus === "building") {
    label = "Building";
    role = "info";
    canServe = false;
  } else if (normalizedStatus === "deploying") {
    label = "Deploying";
    role = "info";
    canServe = false;
  } else if (normalizedStatus === "superseded") {
    label = "Superseded";
    role = "neutral";
    canServe = false;
  } else if (isLive) {
    if (health.state === "unhealthy") {
      label = "Live · Unhealthy";
      role = "danger";
      canServe = true;
    } else if (
      health.state === "degraded" ||
      health.state === "draining" ||
      health.state === "unreachable"
    ) {
      label = `Live · ${health.label}`;
      role = "warning";
      canServe = true;
    } else if (health.state === "starting") {
      label = "Live · Starting";
      role = "info";
      canServe = false;
    } else if (replicas.known && replicas.ready === 0) {
      if (replicas.total > 0) {
        label = `Live · 0/${replicas.total} ready`;
        role = "warning";
        canServe = false;
      } else {
        label = "Live · 0/0 ready";
        role = "neutral";
        canServe = true;
      }
    } else if (
      replicas.known &&
      replicas.total > 0 &&
      replicas.ready < replicas.total
    ) {
      label = `Live · ${replicas.ready}/${replicas.total} ready`;
      role = "warning";
      canServe = true;
    } else if (health.state === "healthy") {
      label = "Live · Healthy";
      role = "success";
      canServe = true;
    } else {
      label = "Live · Health unknown";
      role = "info";
      canServe = true;
    }
  } else {
    label = `${rawStatus[0].toUpperCase()}${rawStatus.slice(1)}`;
    role = "neutral";
    canServe = false;
  }

  const muiColor = ROLE_TO_MUI_COLOR[role] || "default";
  const canTest = Boolean(endpointUrl) && canServe;

  return {
    label,
    role,
    muiColor,
    isLive,
    isStopped,
    canServe,
    canTest,
    endpointUrl,
    replicas,
    health,
  };
}
