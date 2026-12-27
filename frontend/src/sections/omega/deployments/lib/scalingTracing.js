// Shared Scaling & Concurrency + Opt-In Observe Tracing model, defaults,
// validation and cost/capacity helpers for Deployments (Create Wizard + Detail).

import {
  DEPLOYMENT_TIER_LIMITS,
  PLAN_ALIAS_MAP,
} from "src/sections/settings/PricingV3/constants";

/** Fail-safe default tier when a workspace plan is unknown or missing (never assumes Team). */
export const DEFAULT_UNKNOWN_DEPLOYMENT_PLAN = "developer";

/** Stands in for a plan on a self-hosted installation, which has none. */
export const SELF_HOSTED_DEPLOYMENT_PLAN = "self_hosted";

/** The most replicas Omega's deployment API accepts; an engine may allow fewer. */
export const SELF_HOSTED_MAX_REPLICAS = 16;

const EXTRA_PLAN_ALIASES = Object.freeze({
  dev: "developer",
  pro: "team",
  pro_plus: "business",
  contract: "enterprise",
  byoc: "enterprise",
});

export const PLAN_MAX_REPLICAS = Object.freeze({
  dev: DEPLOYMENT_TIER_LIMITS.developer.maxReplicas,
  developer: DEPLOYMENT_TIER_LIMITS.developer.maxReplicas,
  free: DEPLOYMENT_TIER_LIMITS.developer.maxReplicas,
  pro: DEPLOYMENT_TIER_LIMITS.team.maxReplicas,
  startup: DEPLOYMENT_TIER_LIMITS.team.maxReplicas,
  team: DEPLOYMENT_TIER_LIMITS.team.maxReplicas,
  pro_plus: DEPLOYMENT_TIER_LIMITS.business.maxReplicas,
  business: DEPLOYMENT_TIER_LIMITS.business.maxReplicas,
  enterprise: DEPLOYMENT_TIER_LIMITS.enterprise.maxReplicas,
  contract: DEPLOYMENT_TIER_LIMITS.enterprise.maxReplicas,
  byoc: DEPLOYMENT_TIER_LIMITS.enterprise.maxReplicas,
  custom: DEPLOYMENT_TIER_LIMITS.enterprise.maxReplicas,
});

export const PLAN_LABELS = Object.freeze({
  dev: DEPLOYMENT_TIER_LIMITS.developer.label,
  developer: DEPLOYMENT_TIER_LIMITS.developer.label,
  free: DEPLOYMENT_TIER_LIMITS.developer.label,
  pro: DEPLOYMENT_TIER_LIMITS.team.label,
  startup: DEPLOYMENT_TIER_LIMITS.team.label,
  team: DEPLOYMENT_TIER_LIMITS.team.label,
  pro_plus: DEPLOYMENT_TIER_LIMITS.business.label,
  business: DEPLOYMENT_TIER_LIMITS.business.label,
  enterprise: DEPLOYMENT_TIER_LIMITS.enterprise.label,
  contract: DEPLOYMENT_TIER_LIMITS.enterprise.label,
  byoc: DEPLOYMENT_TIER_LIMITS.enterprise.label,
  custom: DEPLOYMENT_TIER_LIMITS.enterprise.label,
});

export function normalizeDeploymentPlan(
  rawPlan,
  fallback = DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
) {
  if (typeof rawPlan !== "string") return fallback;
  const key = rawPlan.trim().toLowerCase();
  if (!key) return fallback;
  if (key === SELF_HOSTED_DEPLOYMENT_PLAN) return key;
  if (Object.hasOwn(EXTRA_PLAN_ALIASES, key)) return EXTRA_PLAN_ALIASES[key];
  if (Object.hasOwn(PLAN_ALIAS_MAP, key)) return PLAN_ALIAS_MAP[key];
  if (Object.hasOwn(DEPLOYMENT_TIER_LIMITS, key)) return key;
  return fallback;
}

export function isUnlimitedReplicaCap(cap) {
  if (cap === Infinity) return true;
  return typeof cap === "string" && cap.trim().toLowerCase() === "unlimited";
}

export function planMaxReplicasFor(
  plan,
  fallback = DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
) {
  const tier = normalizeDeploymentPlan(plan, fallback);
  if (tier === SELF_HOSTED_DEPLOYMENT_PLAN) return SELF_HOSTED_MAX_REPLICAS;
  return (
    DEPLOYMENT_TIER_LIMITS[tier]?.maxReplicas ??
    DEPLOYMENT_TIER_LIMITS[DEFAULT_UNKNOWN_DEPLOYMENT_PLAN].maxReplicas
  );
}

export function clampReplicaCountToCap(value, cap) {
  if (isUnlimitedReplicaCap(cap)) return value;
  const n = Number(cap);
  if (!Number.isFinite(n) || n <= 0) return value;
  return Math.min(n, value);
}

function positiveIntegerOrNull(value) {
  const n = Number(value);
  return Number.isInteger(n) && n > 0 ? n : null;
}

export function isGrandfatheredReplicaCap(planCap, existingMaxReplicas) {
  if (isUnlimitedReplicaCap(planCap)) return false;
  const cap = positiveIntegerOrNull(planCap);
  const existing = positiveIntegerOrNull(existingMaxReplicas);
  return cap !== null && existing !== null && existing > cap;
}

export function effectiveReplicaCap(planCap, existingMaxReplicas) {
  if (isUnlimitedReplicaCap(planCap)) return planCap;
  const cap = positiveIntegerOrNull(planCap);
  if (cap === null) return planCap;
  const existing = positiveIntegerOrNull(existingMaxReplicas);
  return existing !== null && existing > cap ? existing : cap;
}

export const DEFAULT_SCALING = Object.freeze({
  minReplicas: 0,
  maxReplicas: 5,
  concurrencyPerReplica: 10,
  idleScaleToZeroSeconds: 300,
});

/**
 * True when the `limits` in a deployment's detail say what the server takes for
 * it: whose limit the number is, or that scaling is not set up. A number alone
 * can be another one than the server takes, for a deployment that kept more
 * than the plan has, for example.
 */
export const saysReplicaLimit = (limits) =>
  ["server", "plan"].includes(limits?.limitedBy) ||
  limits?.maxReplicas === null;

/**
 * How many replicas a deployment may have here. `limit` is the server's own
 * word (lib/useDeploymentLimits.js): a number, null when scaling is not set up
 * there, undefined when it says nothing. With `limitedBy` "plan" it is what the
 * server allows this one deployment, not its limit for all. `plan` is null when
 * there is no plan to read (lib/useDeploymentPlan.js).
 * -> { off, cap, from }. A null `cap` is no limit of the page's own: the server
 * decides, and gives its reason when it refuses.
 */
export function replicaCapOf({ limit, limitedBy, plan } = {}) {
  if (limit === null) return { off: true, cap: null, from: "server" };
  const server = positiveIntegerOrNull(limit);
  const planned = plan === null ? null : planMaxReplicasFor(plan);
  if (
    server !== null &&
    (planned === null || isUnlimitedReplicaCap(planned) || server <= planned)
  )
    return {
      off: false,
      cap: server,
      from: limitedBy === "plan" ? "deployment" : "server",
    };
  return {
    off: false,
    cap: planned,
    from: planned === null ? null : "plan",
  };
}

/** What EE gives a deployment whose create names no replica limits. */
export const SERVER_DEFAULT_SCALING = Object.freeze({
  minReplicas: 1,
  maxReplicas: 1,
});

/** The limits a new deployment starts with, or null where scaling is off. */
export function defaultScalingFor({ off, cap }) {
  if (off) return null;
  if (cap === null) return { ...DEFAULT_SCALING, ...SERVER_DEFAULT_SCALING };
  const maxReplicas = Math.max(
    1,
    clampReplicaCountToCap(DEFAULT_SCALING.maxReplicas, cap),
  );
  return {
    ...DEFAULT_SCALING,
    minReplicas: Math.min(DEFAULT_SCALING.minReplicas, maxReplicas),
    maxReplicas,
  };
}

export const DEFAULT_TRACING = Object.freeze({
  enabled: false,
  projectId: "",
  projectName: "",
  sampleRate: 1,
});

/** The Observe project EE sends a deployment's traces to. */
export const tracesProjectOf = (name) => `deploy/${name}`;

export const SAMPLING_OPTIONS = [
  {
    value: 1,
    key: "100%",
    label: "100%",
    envValue: "1.0",
    hint: "Every request",
  },
  {
    value: 0.1,
    key: "10%",
    label: "10%",
    envValue: "0.1",
    hint: "1 in 10 + 100% errors",
  },
  {
    value: 0.01,
    key: "1%",
    label: "1%",
    envValue: "0.01",
    hint: "1 in 100 + 100% errors",
  },
  {
    value: "errors_only",
    key: "errors_only",
    label: "Errors only",
    envValue: "errors_only",
    hint: "Errors & slow outliers only",
  },
];

export const WARM_REPLICA_MONTHLY_USD = 28;

export const TRACING_COST_SHIELD_COPY =
  "At 100M req/mo, 1% + 100% Errors keeps tracing around ~$10/mo ($1→$0.50/GB vs LangSmith $5/1K traces).";

function toInt(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.trunc(n) : fallback;
}

export function normalizeSampleRate(raw) {
  if (raw === "errors_only" || raw === "errors" || raw === 0) {
    return "errors_only";
  }
  const n = Number(raw);
  if (n === 0.01) return 0.01;
  if (n === 0.1) return 0.1;
  return 1;
}

export function formatSampleRate(rate) {
  const normalized = normalizeSampleRate(rate);
  const found = SAMPLING_OPTIONS.find((opt) => opt.value === normalized);
  return found ? found.label : "100%";
}

export function sampleRateEnvValue(rate) {
  const normalized = normalizeSampleRate(rate);
  const found = SAMPLING_OPTIONS.find((opt) => opt.value === normalized);
  return found ? found.envValue : "1.0";
}

export function readScaleContract(deployment) {
  const scale = deployment?.scale;
  if (
    !scale ||
    typeof scale !== "object" ||
    !Number.isSafeInteger(scale.min) ||
    scale.min < 0 ||
    !Number.isSafeInteger(scale.max) ||
    scale.max < 1 ||
    scale.max < scale.min ||
    !Number.isSafeInteger(scale.generation) ||
    scale.generation < 0
  ) {
    return null;
  }
  return {
    min: scale.min,
    max: scale.max,
    generation: scale.generation,
  };
}

export function normalizeScaling(raw = {}) {
  const src = raw && typeof raw === "object" ? raw : {};
  // EE's deployment detail sends `scale: {min, max, generation}`; the FA form
  // state uses `{minReplicas, maxReplicas}`. Accept both.
  const minReplicas = Math.max(
    0,
    toInt(src.minReplicas ?? src.min, DEFAULT_SCALING.minReplicas),
  );
  const maxReplicas = Math.max(
    Math.max(1, minReplicas),
    toInt(src.maxReplicas ?? src.max, DEFAULT_SCALING.maxReplicas),
  );
  const concurrencyPerReplica = Math.min(
    100,
    Math.max(1, toInt(src.concurrencyPerReplica, DEFAULT_SCALING.concurrencyPerReplica)),
  );
  const idleScaleToZeroSeconds = Math.min(
    3600,
    Math.max(30, toInt(src.idleScaleToZeroSeconds, DEFAULT_SCALING.idleScaleToZeroSeconds)),
  );
  const generation = Number.isSafeInteger(src.generation)
    ? src.generation
    : undefined;
  return {
    minReplicas,
    maxReplicas,
    concurrencyPerReplica,
    idleScaleToZeroSeconds,
    // Carried so Save sends the generation the limits were read at.
    ...(generation !== undefined ? { generation } : {}),
  };
}

export function normalizeTracing(raw = {}, observeFallback = null) {
  const src = raw && typeof raw === "object" ? raw : {};
  const hasExplicit = typeof src.enabled === "boolean";
  const linkedObserve =
    observeFallback && observeFallback.link === "linked" && observeFallback.projectId
      ? observeFallback
      : null;

  const enabled = hasExplicit ? src.enabled : Boolean(linkedObserve);
  const projectId = String(src.projectId || linkedObserve?.projectId || "");
  const projectName = String(src.projectName || linkedObserve?.projectName || "");
  const sampleRate = normalizeSampleRate(src.sampleRate ?? DEFAULT_TRACING.sampleRate);
  const fallback =
    observeFallback && typeof observeFallback === "object"
      ? observeFallback
      : null;
  const captureContent =
    typeof src.captureContent === "boolean"
      ? src.captureContent
      : typeof fallback?.captureContent === "boolean"
        ? fallback.captureContent
        : undefined;

  return {
    enabled,
    projectId,
    projectName,
    sampleRate,
    // Preserve the stored content-capture setting of a deployment being
    // reloaded or redeployed (from EE's observe view); absent on a new
    // deployment, where it follows `enabled`.
    ...(typeof captureContent === "boolean" ? { captureContent } : {}),
  };
}

export function scalingProblems(
  scaling,
  {
    plan,
    planCap,
    capFrom = "plan",
    existingMaxReplicas,
    existingMinReplicas = undefined,
  } = {},
) {
  const s = scaling || DEFAULT_SCALING;
  const problems = {};
  const minR = Number(s.minReplicas);
  const maxR = Number(s.maxReplicas);
  const conc = Number(s.concurrencyPerReplica);
  const idle = Number(s.idleScaleToZeroSeconds);
  const resolvedCap =
    planCap !== undefined
      ? planCap
      : plan !== undefined
        ? planMaxReplicasFor(plan)
        : PLAN_MAX_REPLICAS[DEFAULT_UNKNOWN_DEPLOYMENT_PLAN];
  const numericCap =
    !isUnlimitedReplicaCap(resolvedCap) &&
    typeof resolvedCap === "number" &&
    Number.isFinite(resolvedCap) &&
    resolvedCap > 0
      ? resolvedCap
      : null;
  const grandfathered = isGrandfatheredReplicaCap(
    numericCap,
    existingMaxReplicas,
  );
  const maxAllowed = grandfathered ? Number(existingMaxReplicas) : numericCap;

  if (!Number.isInteger(minR) || minR < 0) {
    problems.minReplicas = "Min replicas must be 0 or greater.";
  }
  if (!Number.isInteger(maxR) || maxR < 1) {
    problems.maxReplicas = "Max replicas must be at least 1.";
  } else if (
    (capFrom === "server" || capFrom === "deployment") &&
    numericCap !== null
  ) {
    // The server's word has no exception: only limits that stay as they are pass.
    const stays =
      maxR === Number(existingMaxReplicas) &&
      minR === Number(existingMinReplicas ?? minR);
    const who =
      capFrom === "server" ? "This server allows" : "This deployment may have";
    const atMost = `${who} at most ${numericCap} ${numericCap === 1 ? "replica" : "replicas"}.`;
    if (minR > numericCap && !stays) problems.minReplicas = atMost;
    if (maxR > numericCap && !stays) problems.maxReplicas = atMost;
    else if (maxR < minR && !problems.minReplicas)
      problems.maxReplicas = "Max replicas must be at least min replicas.";
  } else if (Number.isInteger(minR) && maxR < minR) {
    problems.maxReplicas = "Max replicas must be at least min replicas.";
  } else if (maxAllowed !== null && maxR > maxAllowed) {
    problems.maxReplicas = grandfathered
      ? `Exceeds plan cap of ${numericCap} replicas (existing deployment is grandfathered at ${maxAllowed}).`
      : plan === SELF_HOSTED_DEPLOYMENT_PLAN
        ? `At most ${numericCap} replicas.`
        : `Exceeds plan cap of ${numericCap} replicas.`;
  }
  if (!Number.isInteger(conc) || conc < 1 || conc > 100) {
    problems.concurrencyPerReplica = "Concurrency must be between 1 and 100.";
  }
  if (minR === 0 && (!Number.isInteger(idle) || idle < 30 || idle > 3600)) {
    problems.idleScaleToZeroSeconds = "Idle timeout must be between 30s and 3600s.";
  }
  return problems;
}

export function tracingProblems(tracing) {
  const t = tracing || DEFAULT_TRACING;
  if (!t.enabled) return {};
  if (!t.projectId && !t.projectName) {
    return {
      projectId: "Select or create an Observe project to enable tracing.",
    };
  }
  return {};
}

export function maxConcurrentCalls(scaling) {
  const s = normalizeScaling(scaling);
  return s.maxReplicas * s.concurrencyPerReplica;
}

export function capacityRateSummary(scaling) {
  const s = normalizeScaling(scaling);
  return `${s.minReplicas}–${s.maxReplicas} replicas · $0.048/vCPU-h + $0.015/GiB-h active ($0 idle) · 1M edge reqs/mo free, then $0.40/1M`;
}

export function warmReplicaEstimateCopy(minReplicas) {
  const count = Math.max(0, toInt(minReplicas, 0));
  if (count === 0) {
    return "Scale-to-Zero · $0 idle — spins down automatically when traffic stops.";
  }
  const est = count * WARM_REPLICA_MONTHLY_USD;
  return `Always-Warm (${count}× pinned) · ~$${est}/mo for 0.5c/1G vs Mastra $100/mo · LangSmith $380/mo.`;
}

export function defaultObserveProjectName(deploymentName) {
  const clean = String(deploymentName || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return clean ? `deploy-${clean}` : "deploy-agent";
}

export function autoInjectedOtlpVars(tracing) {
  const t = normalizeTracing(tracing);
  if (!t.enabled) return [];
  return [
    { key: "FI_TRACING_ENABLED", value: "true" },
    { key: "FI_PROJECT_NAME", value: t.projectName || t.projectId || "unselected" },
    { key: "FI_SAMPLE_RATE", value: sampleRateEnvValue(t.sampleRate) },
  ];
}
