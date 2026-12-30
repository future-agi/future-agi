import {
  omegaFetch as sharedOmegaFetch,
  omegaJson as sharedOmegaJson,
  requireList,
} from "src/sections/omega/shared";

import { newIdempotencyKey } from "./idempotency";

const ROOT = "/workspace/deployments";
const ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/;
const SAFE_SEGMENT_RE = /^[A-Za-z0-9][A-Za-z0-9._:@-]{0,255}$/;
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

function segment(id, label = "deployment id") {
  if (typeof id !== "string" || !ID_RE.test(id) || id.includes("..")) {
    throw new TypeError(`Not a valid ${label}: ${JSON.stringify(id)}`);
  }
  return encodeURIComponent(id);
}

function safePart(value, label = "identifier") {
  if (
    typeof value !== "string" ||
    !SAFE_SEGMENT_RE.test(value) ||
    value.includes("..")
  ) {
    throw new TypeError(`Not a valid ${label}: ${JSON.stringify(value)}`);
  }
  return encodeURIComponent(value);
}

function positiveInt(value, label = "revision") {
  if (!Number.isSafeInteger(value) || value < 1) {
    throw new TypeError(`${label} must be a positive integer.`);
  }
  return value;
}

function nonNegativeInt(value, label = "expectedVersion") {
  if (!Number.isSafeInteger(value) || value < 0) {
    throw new TypeError(`${label} must be a non-negative integer.`);
  }
  return value;
}

function keyed(idempotencyKey, prefix = "settings") {
  const key =
    typeof idempotencyKey === "string" && idempotencyKey.trim()
      ? idempotencyKey.trim()
      : newIdempotencyKey(prefix);
  return { "Idempotency-Key": key };
}

/** Only what a page shows of the Slack connection. */
const noticeSlackOf = (body) => ({
  connected: body?.connected === true,
  teamName: body?.teamName,
  needsToken: body?.needsToken === true,
  lastRefusal: body?.lastRefusal,
});

function unwrapDeployment(body) {
  return body?.deployment || body;
}

export const deploymentSettingsRoutes = {
  one: (id) => `${ROOT}/${segment(id)}`,
  suspend: (id) => `${ROOT}/${segment(id)}/suspend`,
  unsuspend: (id) => `${ROOT}/${segment(id)}/unsuspend`,
  revisionEnv: (id, revision) =>
    `${ROOT}/${segment(id)}/revisions/${positiveInt(revision)}/env`,
  revisionSize: (id, revision) =>
    `${ROOT}/${segment(id)}/revisions/${positiveInt(revision)}/size`,
  revisionRebuild: (id, revision) =>
    `${ROOT}/${segment(id)}/revisions/${positiveInt(revision)}/rebuild`,
  revisionCancel: (id, revision) =>
    `${ROOT}/${segment(id)}/revisions/${positiveInt(revision)}/cancel`,
  revisionSbom: (id, revision) =>
    `${ROOT}/${segment(id)}/revisions/${positiveInt(revision)}/sbom`,
  revisionCompare: (id, fromRev, toRev) =>
    `${ROOT}/${segment(id)}/revisions/${positiveInt(fromRev)}/compare/${positiveInt(toRev)}`,
  envGroups: () => `${ROOT}/env-groups`,
  envGroup: (groupId) => `${ROOT}/env-groups/${safePart(groupId, "group id")}`,
  deploymentEnvGroup: (id, groupId) =>
    `${ROOT}/${segment(id)}/env-groups/${safePart(groupId, "group id")}`,
  domains: (id) => `${ROOT}/${segment(id)}/domains`,
  domain: (id, hostname) =>
    `${ROOT}/${segment(id)}/domains/${safePart(hostname, "hostname")}`,
  domainVerify: (id, hostname) =>
    `${ROOT}/${segment(id)}/domains/${safePart(hostname, "hostname")}/verify`,
  allowedOrigins: (id) => `${ROOT}/${segment(id)}/allowed-origins`,
  outboundAddresses: () => `${ROOT}/outbound-addresses`,
  privateNetwork: (id) => `${ROOT}/${segment(id)}/private-network`,
  networkRestrictions: (id) => `${ROOT}/${segment(id)}/network-restrictions`,
  accessKeys: (id) => `${ROOT}/${segment(id)}/access-keys`,
  accessKey: (id, keyId) =>
    `${ROOT}/${segment(id)}/access-keys/${safePart(keyId, "access key id")}`,
  accessKeyRotate: (id, keyId) =>
    `${ROOT}/${segment(id)}/access-keys/${safePart(keyId, "access key id")}/rotate`,
  accessToken: (id) => `${ROOT}/${segment(id)}/access-token`,
  accessTokenPrevious: (id) => `${ROOT}/${segment(id)}/access-token/previous`,
  logRetention: (id) => `${ROOT}/${segment(id)}/log-retention`,
  runLimits: (id) => `${ROOT}/${segment(id)}/run-limits`,
  sizes: () => `${ROOT}/sizes`,
  volumes: (id) => `${ROOT}/${segment(id)}/volumes`,
  volumeGrow: (id, volumeId) =>
    `${ROOT}/${segment(id)}/volumes/${safePart(volumeId, "volume id")}/grow`,
  buildCacheClear: (id) => `${ROOT}/${segment(id)}/build-cache/clear`,
  privateRegistry: (id) => `${ROOT}/${segment(id)}/private-registry`,
  modelSpendLimit: (id) => `${ROOT}/${segment(id)}/model-spend-limit`,
  scalingEvents: (id) => `${ROOT}/${segment(id)}/scaling-events`,
  exec: (id) => `${ROOT}/${segment(id)}/exec`,
  execCancel: (id, execId) =>
    `${ROOT}/${segment(id)}/exec/${safePart(execId, "exec id")}/cancel`,
  healthCheck: (id) => `${ROOT}/${segment(id)}/health-check`,
  vulnerabilityPolicy: (id) => `${ROOT}/${segment(id)}/vulnerability-policy`,
  vulnerabilityWaivers: (id) =>
    `${ROOT}/${segment(id)}/vulnerability-waivers`,
  vulnerabilityWaiver: (id, waiverId) =>
    `${ROOT}/${segment(id)}/vulnerability-waivers/${safePart(waiverId, "waiver id")}`,
  alerts: (id) => `${ROOT}/${segment(id)}/alerts`,
  alert: (id, ruleId) =>
    `${ROOT}/${segment(id)}/alerts/${safePart(ruleId, "alert id")}`,
  alertNotificationTargets: (id) =>
    `${ROOT}/${segment(id)}/alerts/notification-targets`,
  cronJobs: (id) => `${ROOT}/${segment(id)}/cron-jobs`,
  cronJob: (id, jobId) =>
    `${ROOT}/${segment(id)}/cron-jobs/${safePart(jobId, "cron job id")}`,
  cronJobRun: (id, jobId) =>
    `${ROOT}/${segment(id)}/cron-jobs/${safePart(jobId, "cron job id")}/run`,
  cronJobRuns: (id, jobId) =>
    `${ROOT}/${segment(id)}/cron-jobs/${safePart(jobId, "cron job id")}/runs`,
  deployHooks: (id) => `${ROOT}/${segment(id)}/deploy-hooks`,
  deployHook: (id, hookId) =>
    `${ROOT}/${segment(id)}/deploy-hooks/${safePart(hookId, "deploy hook id")}`,
  deployHookRotate: (id, hookId) =>
    `${ROOT}/${segment(id)}/deploy-hooks/${safePart(hookId, "deploy hook id")}/rotate`,
  runNotices: (id) => `${ROOT}/${segment(id)}/run-notices`,
  notifications: (id) => `${ROOT}/${segment(id)}/notifications`,
  notification: (id, ruleId) =>
    `${ROOT}/${segment(id)}/notifications/${safePart(ruleId, "notification id")}`,
  githubSource: (id) => `${ROOT}/${segment(id)}/source/github`,
  githubWebhookSecret: (id) =>
    `${ROOT}/${segment(id)}/source/github/webhook-secret`,
  githubInstallations: () => "/workspace/github/installations",
  githubRepos: (installationId) =>
    `/workspace/github/installations/${safePart(installationId, "GitHub account id")}/repos`,
  githubRetry: (id) => `${ROOT}/${segment(id)}/source/github/retry`,
  previews: (id) => `${ROOT}/${segment(id)}/previews`,
  previewSettings: (id) => `${ROOT}/${segment(id)}/previews/settings`,
  preview: (id, prNumber) =>
    `${ROOT}/${segment(id)}/previews/${positiveInt(Number(prNumber), "pull request number")}`,
  metricsPush: (id) => `${ROOT}/${segment(id)}/metrics/push`,
  noticeSlack: () => "/workspace/notifications/slack",
  noticeSlackChannels: () => "/workspace/notifications/slack/channels",
  events: (id) => `${ROOT}/${segment(id)}/events`,
  usage: (id) => `${ROOT}/${segment(id)}/usage`,
  metrics: (id) => `${ROOT}/${segment(id)}/metrics`,
  revisionMetrics: (id) => `${ROOT}/${segment(id)}/metrics/revisions`,
};

export const LOG_RETENTION_DAYS = [7, 14, 30, 90];
export const ALERT_METRICS = [
  "error_rate",
  "p95_ms",
  "restarts",
  "cpu_pct",
  "memory_pct",
];
export const ALERT_WINDOWS = [5, 15, 60];
export const ALERT_EVENT_KINDS = [
  "deploy_failed",
  "deploy_succeeded",
  "rolled_back",
  "revision_cancelled",
  "deleted",
];
export const NOTIFICATION_EVENTS = [
  "succeeded",
  "failed",
  "rolled_back",
  "rollback_failed",
];

/**
 * Parse NAME=value lines into a plain object; returns null if any non-blank
 * line has an invalid name or lacks `=`.
 */
export function parseEnvLines(text) {
  if (typeof text !== "string") return null;
  const out = {};
  for (const rawLine of text.split(/\r?\n/u)) {
    if (!rawLine.trim()) continue;
    const eq = rawLine.indexOf("=");
    if (eq <= 0) return null;
    const key = rawLine.slice(0, eq).trim();
    if (!ENV_NAME_RE.test(key)) return null;
    out[key] = rawLine.slice(eq + 1);
  }
  return out;
}

/**
 * Split a shell-like command line into an argv array (supports single/double
 * quotes and backslash escapes); returns null on unclosed quotes or empty input.
 */
export function splitCommandLine(line) {
  if (typeof line !== "string") return null;
  const argv = [];
  let current = "";
  let quote = null;
  let hasToken = false;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (quote === "'") {
      if (ch === "'") {
        quote = null;
      } else {
        current += ch;
      }
      continue;
    }
    if (quote === '"') {
      if (ch === '"') {
        quote = null;
      } else if (ch === "\\" && i + 1 < line.length) {
        i += 1;
        current += line[i];
      } else {
        current += ch;
      }
      continue;
    }
    if (/\s/.test(ch)) {
      if (hasToken) {
        argv.push(current);
        current = "";
        hasToken = false;
      }
      continue;
    }
    hasToken = true;
    if (ch === "'" || ch === '"') {
      quote = ch;
    } else if (ch === "\\" && i + 1 < line.length) {
      i += 1;
      current += line[i];
    } else {
      current += ch;
    }
  }
  if (quote !== null) return null;
  if (hasToken) argv.push(current);
  return argv.length > 0 ? argv : null;
}

/**
 * Validate a relative health-check path matching the server's path grammar.
 */
export function isValidHealthPath(value) {
  if (
    typeof value !== "string" ||
    value.length < 1 ||
    value.length > 256 ||
    !value.startsWith("/") ||
    value.startsWith("//")
  ) {
    return false;
  }
  if (!/^[A-Za-z0-9\-._~!$&'()*+,=:@/%]+$/u.test(value)) return false;
  return !value.split("/").some((part) => part === "." || part === "..");
}

/**
 * Validate a PEM-encoded public key block (rejects private keys).
 */
export function isValidPublicKeyPem(text) {
  return (
    typeof text === "string" &&
    /^-----BEGIN PUBLIC KEY-----[A-Za-z0-9+/=\s]+-----END PUBLIC KEY-----$/u.test(
      text.trim(),
    )
  );
}

/**
 * Extended deployment management API client covering all deployment settings,
 * domains, access keys, env groups, alerts, cron jobs, webhooks, resources,
 * security policies, and observability routes exposed by `/workspace/deployments`.
 */
export function createDeploymentSettingsApi({
  omegaJson = sharedOmegaJson,
  omegaFetch = sharedOmegaFetch,
} = {}) {
  const patchDeployment = (id, body, { idempotencyKey, prefix = "patch" } = {}) => {
    nonNegativeInt(body?.expectedVersion, "expectedVersion");
    return omegaJson(deploymentSettingsRoutes.one(id), {
      method: "PATCH",
      json: body,
      headers: keyed(idempotencyKey, prefix),
    }).then(unwrapDeployment);
  };

  return {
    // --- General metadata, tags, lifecycle & record-only PATCH settings ---
    updateMetadata: (
      id,
      { expectedVersion, displayName, description } = {},
      { idempotencyKey } = {},
    ) => {
      const body = { expectedVersion };
      if (displayName !== undefined) body.displayName = displayName;
      if (description !== undefined) body.description = description;
      if (displayName === undefined && description === undefined) {
        throw new TypeError(
          "Provide displayName and/or description to update deployment metadata.",
        );
      }
      return patchDeployment(id, body, { idempotencyKey, prefix: "meta" });
    },

    updateTags: (id, { expectedVersion, tags } = {}, { idempotencyKey } = {}) => {
      if (!tags || typeof tags !== "object" || Array.isArray(tags)) {
        throw new TypeError("tags must be a key/value object.");
      }
      return patchDeployment(
        id,
        { expectedVersion, tags },
        { idempotencyKey, prefix: "tags" },
      );
    },

    updateAutoRollback: (
      id,
      { expectedVersion, autoRollback } = {},
      { idempotencyKey } = {},
    ) =>
      patchDeployment(
        id,
        { expectedVersion, autoRollback },
        { idempotencyKey, prefix: "autorollback" },
      ),

    updateRateLimit: (
      id,
      { expectedVersion, rateLimit } = {},
      { idempotencyKey } = {},
    ) =>
      patchDeployment(
        id,
        { expectedVersion, rateLimit },
        { idempotencyKey, prefix: "ratelimit" },
      ),

    updateMaintenance: (
      id,
      { expectedVersion, maintenance } = {},
      { idempotencyKey } = {},
    ) =>
      patchDeployment(
        id,
        { expectedVersion, maintenance },
        { idempotencyKey, prefix: "maintenance" },
      ),

    updatePreDeploy: (
      id,
      { expectedVersion, preDeploy } = {},
      { idempotencyKey } = {},
    ) =>
      patchDeployment(
        id,
        { expectedVersion, preDeploy },
        { idempotencyKey, prefix: "predeploy" },
      ),

    updateVerifiedImages: (
      id,
      { expectedVersion, requireVerifiedImages, imageSigningKeys } = {},
      { idempotencyKey } = {},
    ) => {
      const body = { expectedVersion };
      if (requireVerifiedImages !== undefined) {
        body.requireVerifiedImages = requireVerifiedImages;
      }
      if (imageSigningKeys !== undefined) {
        body.imageSigningKeys = imageSigningKeys;
      }
      return patchDeployment(id, body, { idempotencyKey, prefix: "verified" });
    },

    updateWaitForCi: (
      id,
      { expectedVersion, waitForCi } = {},
      { idempotencyKey } = {},
    ) =>
      patchDeployment(
        id,
        { expectedVersion, waitForCi },
        { idempotencyKey, prefix: "waitci" },
      ),

    suspend: (id, { expectedRevision } = {}, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.suspend(id), {
        method: "POST",
        json: { expectedRevision: positiveInt(expectedRevision, "expectedRevision") },
        headers: keyed(idempotencyKey, "suspend"),
      }).then(unwrapDeployment),

    unsuspend: (id, { expectedRevision } = {}, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.unsuspend(id), {
        method: "POST",
        json: { expectedRevision: positiveInt(expectedRevision, "expectedRevision") },
        headers: keyed(idempotencyKey, "unsuspend"),
      }).then(unwrapDeployment),

    // --- Live revision environment, secret refs, Studio toggle & run webhooks ---
    updateRevisionEnv: (
      id,
      revision,
      { expectedRevision, set, unset, secretRefs, serve, runWebhooks, message } = {},
      { idempotencyKey } = {},
    ) => {
      const body = {
        expectedRevision: positiveInt(expectedRevision ?? revision, "expectedRevision"),
        ...(set !== undefined ? { set } : {}),
        ...(unset !== undefined ? { unset } : {}),
        ...(secretRefs !== undefined ? { secretRefs } : {}),
        ...(serve !== undefined ? { serve } : {}),
        ...(runWebhooks !== undefined ? { runWebhooks } : {}),
        ...(message !== undefined ? { message } : {}),
      };
      return omegaJson(deploymentSettingsRoutes.revisionEnv(id, revision), {
        method: "POST",
        json: body,
        headers: keyed(idempotencyKey, "env"),
      }).then(unwrapDeployment);
    },

    // --- Shared workspace environment groups ---
    listEnvGroups: () =>
      omegaJson(deploymentSettingsRoutes.envGroups()).then(
        (body) => body?.groups ?? [],
      ),

    createEnvGroup: ({ name, set = {} } = {}, { idempotencyKey } = {}) => {
      if (typeof name !== "string" || !name.trim()) {
        throw new TypeError("Environment group name is required.");
      }
      return omegaJson(deploymentSettingsRoutes.envGroups(), {
        method: "POST",
        json: { name: name.trim(), set },
        headers: keyed(idempotencyKey, "envgrp"),
      });
    },

    reviseEnvGroup: (
      groupId,
      { expectedRevision, set = {}, unset = [] } = {},
      { idempotencyKey } = {},
    ) =>
      omegaJson(deploymentSettingsRoutes.envGroup(groupId), {
        method: "PUT",
        json: {
          expectedRevision: positiveInt(expectedRevision, "expectedRevision"),
          set,
          unset,
        },
        headers: keyed(idempotencyKey, "envgrp-rev"),
      }),

    deleteEnvGroup: (groupId, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.envGroup(groupId), {
        method: "DELETE",
        headers: keyed(idempotencyKey, "envgrp-del"),
      }),

    linkEnvGroup: (
      id,
      groupId,
      { expectedRevision } = {},
      { idempotencyKey } = {},
    ) =>
      omegaJson(deploymentSettingsRoutes.deploymentEnvGroup(id, groupId), {
        method: "PUT",
        json: { expectedRevision: positiveInt(expectedRevision, "expectedRevision") },
        headers: keyed(idempotencyKey, "envgrp-link"),
      }),

    unlinkEnvGroup: (
      id,
      groupId,
      { expectedRevision } = {},
      { idempotencyKey } = {},
    ) =>
      omegaJson(deploymentSettingsRoutes.deploymentEnvGroup(id, groupId), {
        method: "DELETE",
        json: { expectedRevision: positiveInt(expectedRevision, "expectedRevision") },
        headers: keyed(idempotencyKey, "envgrp-unlink"),
      }),

    // --- Custom domains, allowed origins & networking ---
    listDomains: (id) =>
      omegaJson(deploymentSettingsRoutes.domains(id)).then(
        (body) => body?.domains ?? [],
      ),

    addDomain: (id, { hostname } = {}, { idempotencyKey } = {}) => {
      if (typeof hostname !== "string" || !hostname.trim()) {
        throw new TypeError("Hostname is required.");
      }
      return omegaJson(deploymentSettingsRoutes.domains(id), {
        method: "POST",
        json: { hostname: hostname.trim().toLowerCase() },
        headers: keyed(idempotencyKey, "domain"),
      });
    },

    verifyDomain: (id, hostname) =>
      omegaJson(deploymentSettingsRoutes.domainVerify(id, hostname), {
        method: "POST",
      }),

    removeDomain: (id, hostname) =>
      omegaJson(deploymentSettingsRoutes.domain(id, hostname), {
        method: "DELETE",
      }),

    getAllowedOrigins: (id) =>
      omegaJson(deploymentSettingsRoutes.allowedOrigins(id)),

    updateAllowedOrigins: (
      id,
      { expectedVersion, origins } = {},
      { idempotencyKey } = {},
    ) => {
      if (!Array.isArray(origins)) {
        throw new TypeError("origins must be an array of origin strings.");
      }
      return omegaJson(deploymentSettingsRoutes.allowedOrigins(id), {
        method: "PUT",
        json: {
          expectedVersion: nonNegativeInt(expectedVersion),
          origins,
        },
        headers: keyed(idempotencyKey, "origins"),
      });
    },

    getOutboundAddresses: () =>
      omegaJson(deploymentSettingsRoutes.outboundAddresses()).then(
        (body) => body?.outboundAddresses ?? body,
      ),

    getPrivateNetwork: (id) =>
      omegaJson(deploymentSettingsRoutes.privateNetwork(id)).then(
        (body) => body?.privateNetwork ?? body,
      ),

    getNetworkRestrictions: (id) =>
      omegaJson(deploymentSettingsRoutes.networkRestrictions(id)),

    updateNetworkRestrictions: (
      id,
      {
        expectedVersion,
        inboundAllowlist,
        outboundMode,
        outboundHosts,
        privateNetworkEnabled,
      } = {},
      { idempotencyKey } = {},
    ) => {
      const json = {
        ...(expectedVersion !== undefined
          ? { expectedVersion: nonNegativeInt(expectedVersion) }
          : {}),
        ...(inboundAllowlist !== undefined ? { inboundAllowlist } : {}),
        ...(outboundMode !== undefined ? { outboundMode } : {}),
        ...(outboundHosts !== undefined ? { outboundHosts } : {}),
        ...(typeof privateNetworkEnabled === "boolean"
          ? { privateNetworkEnabled }
          : {}),
      };
      return omegaJson(deploymentSettingsRoutes.networkRestrictions(id), {
        method: "PUT",
        json,
        headers: keyed(idempotencyKey, "net"),
      });
    },

    // --- Named access keys & legacy access token overlap control ---
    listAccessKeys: (id) =>
      omegaJson(deploymentSettingsRoutes.accessKeys(id)).then((body) => ({
        keys: Array.isArray(body?.keys) ? body.keys : [],
        restartRequired: body?.restartRequired === true,
      })),

    createAccessKey: (id, { name } = {}, { idempotencyKey } = {}) => {
      if (typeof name !== "string" || !name.trim()) {
        throw new TypeError("Access key name is required.");
      }
      return omegaJson(deploymentSettingsRoutes.accessKeys(id), {
        method: "POST",
        json: { name: name.trim() },
        headers: keyed(idempotencyKey, "ak-create"),
      });
    },

    rotateAccessKey: (id, keyId, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.accessKeyRotate(id, keyId), {
        method: "POST",
        json: {},
        headers: keyed(idempotencyKey, "ak-rotate"),
      }),

    revokeAccessKey: (id, keyId, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.accessKey(id, keyId), {
        method: "DELETE",
        headers: keyed(idempotencyKey, "ak-revoke"),
      }),

    stopPreviousToken: (id) =>
      omegaJson(deploymentSettingsRoutes.accessTokenPrevious(id), {
        method: "DELETE",
      }).then(unwrapDeployment),

    // --- Resources, limits, compute sizes, volumes, build cache, registry, exec & spend ---
    updateLogRetention: (
      id,
      { logRetentionDays } = {},
      { idempotencyKey } = {},
    ) => {
      if (
        logRetentionDays !== null &&
        !LOG_RETENTION_DAYS.includes(logRetentionDays)
      ) {
        throw new TypeError("logRetentionDays must be 7, 14, 30, 90, or null.");
      }
      return omegaJson(deploymentSettingsRoutes.logRetention(id), {
        method: "PUT",
        json: { logRetentionDays },
        headers: keyed(idempotencyKey, "logret"),
      });
    },

    updateRunLimits: (id, { runLimits } = {}, { idempotencyKey } = {}) => {
      if (runLimits !== null) {
        if (
          !runLimits ||
          typeof runLimits !== "object" ||
          !Number.isSafeInteger(runLimits.perReplica) ||
          runLimits.perReplica < 1 ||
          runLimits.perReplica > 1000 ||
          !Number.isSafeInteger(runLimits.queueDepth) ||
          runLimits.queueDepth < 0 ||
          runLimits.queueDepth > 10000
        ) {
          throw new TypeError(
            "runLimits requires integer perReplica (1..1000) and queueDepth (0..10000), or null.",
          );
        }
      }
      return omegaJson(deploymentSettingsRoutes.runLimits(id), {
        method: "PUT",
        json: { runLimits },
        headers: keyed(idempotencyKey, "runlim"),
      });
    },

    listSizes: () =>
      omegaJson(deploymentSettingsRoutes.sizes()).then(
        (body) => body?.sizes ?? [],
      ),

    changeSize: (id, revision, { size } = {}, { idempotencyKey } = {}) => {
      if (typeof size !== "string" || !size.trim()) {
        throw new TypeError("Deployment size id is required.");
      }
      return omegaJson(deploymentSettingsRoutes.revisionSize(id, revision), {
        method: "POST",
        json: { size: size.trim() },
        headers: keyed(idempotencyKey, "size"),
      }).then(unwrapDeployment);
    },

    listVolumes: (id) =>
      omegaJson(deploymentSettingsRoutes.volumes(id)).then(
        (body) => body?.volumes ?? [],
      ),

    attachVolume: (
      id,
      { mountPath, sizeBytes } = {},
      { idempotencyKey } = {},
    ) => {
      if (typeof mountPath !== "string" || !mountPath.startsWith("/")) {
        throw new TypeError("Volume mountPath must be an absolute path.");
      }
      positiveInt(sizeBytes, "sizeBytes");
      return omegaJson(deploymentSettingsRoutes.volumes(id), {
        method: "POST",
        json: { mountPath: mountPath.trim(), sizeBytes },
        headers: keyed(idempotencyKey, "vol-add"),
      }).then((body) => body?.volume ?? body);
    },

    growVolume: (id, volumeId, { sizeBytes } = {}, { idempotencyKey } = {}) => {
      positiveInt(sizeBytes, "sizeBytes");
      return omegaJson(deploymentSettingsRoutes.volumeGrow(id, volumeId), {
        method: "POST",
        json: { sizeBytes },
        headers: keyed(idempotencyKey, "vol-grow"),
      }).then((body) => body?.volume ?? body);
    },

    clearBuildCache: (
      id,
      { expectedRevision = null } = {},
      { idempotencyKey } = {},
    ) => {
      if (expectedRevision !== null) {
        positiveInt(expectedRevision, "expectedRevision");
      }
      return omegaJson(deploymentSettingsRoutes.buildCacheClear(id), {
        method: "POST",
        json: { expectedRevision },
        headers: keyed(idempotencyKey, "cache"),
      });
    },

    updatePrivateRegistry: (
      id,
      { privateRegistry } = {},
      { idempotencyKey } = {},
    ) =>
      omegaJson(deploymentSettingsRoutes.privateRegistry(id), {
        method: "PUT",
        json: { privateRegistry },
        headers: keyed(idempotencyKey, "registry"),
      }).then(unwrapDeployment),

    getModelSpendLimit: (id) =>
      omegaJson(deploymentSettingsRoutes.modelSpendLimit(id)),

    setModelSpendLimit: (id, { monthlyLimitMicros } = {}) => {
      if (
        monthlyLimitMicros !== null &&
        (!Number.isSafeInteger(monthlyLimitMicros) ||
          monthlyLimitMicros < 1 ||
          monthlyLimitMicros > 1_000_000_000_000)
      ) {
        throw new TypeError(
          "monthlyLimitMicros must be an integer between 1 and 1,000,000,000,000, or null.",
        );
      }
      return omegaJson(deploymentSettingsRoutes.modelSpendLimit(id), {
        method: "PUT",
        json: { monthlyLimitMicros },
      });
    },

    listScalingEvents: (id) =>
      omegaJson(deploymentSettingsRoutes.scalingEvents(id)).then(
        (body) => body?.events ?? [],
      ),

    runCommand: async (
      id,
      { argv, replica } = {},
      { idempotencyKey } = {},
    ) => {
      if (!Array.isArray(argv) || argv.length === 0) {
        throw new TypeError("Command argv must be a non-empty array.");
      }
      const json = {
        argv,
        ...(replica !== undefined && replica !== null && replica !== ""
          ? { replica: nonNegativeInt(Number(replica), "replica") }
          : {}),
      };
      if (typeof omegaFetch === "function") {
        const result = await omegaFetch(deploymentSettingsRoutes.exec(id), {
          method: "POST",
          json,
          raw: true,
          headers: keyed(idempotencyKey, "exec"),
        });
        if (!result.ok) {
          const err = new Error(result.message || "Command failed to start.");
          err.status = result.status;
          err.code = result.code;
          throw err;
        }
        const text = await result.response.text();
        return { raw: text, status: result.status };
      }
      return omegaJson(deploymentSettingsRoutes.exec(id), {
        method: "POST",
        json,
        headers: keyed(idempotencyKey, "exec"),
      });
    },

    cancelCommand: (id, execId) =>
      omegaJson(deploymentSettingsRoutes.execCancel(id, execId), {
        method: "POST",
      }),

    // --- Health check, vulnerability policy & waivers, alerts ---
    updateHealthCheck: (id, { healthCheck } = {}, { idempotencyKey } = {}) => {
      if (healthCheck !== null) {
        if (
          !healthCheck ||
          typeof healthCheck !== "object" ||
          !isValidHealthPath(healthCheck.path) ||
          !Number.isSafeInteger(healthCheck.intervalSeconds) ||
          healthCheck.intervalSeconds < 1 ||
          healthCheck.intervalSeconds > 60 ||
          !Number.isSafeInteger(healthCheck.timeoutSeconds) ||
          healthCheck.timeoutSeconds < 1 ||
          healthCheck.timeoutSeconds > 1800
        ) {
          throw new TypeError(
            "healthCheck requires a valid path, intervalSeconds (1..60), and timeoutSeconds (1..1800), or null.",
          );
        }
      }
      return omegaJson(deploymentSettingsRoutes.healthCheck(id), {
        method: "PUT",
        json: { healthCheck },
        headers: keyed(idempotencyKey, "healthchk"),
      });
    },

    updateVulnerabilityPolicy: (id, policy, { idempotencyKey } = {}) => {
      if (!policy || typeof policy !== "object") {
        throw new TypeError("Vulnerability policy object is required.");
      }
      return omegaJson(deploymentSettingsRoutes.vulnerabilityPolicy(id), {
        method: "PUT",
        json: policy,
        headers: keyed(idempotencyKey, "vulnpol"),
      }).then(unwrapDeployment);
    },

    createVulnerabilityWaiver: (
      id,
      { advisory, package: pkg, expiresAt, reason } = {},
      { idempotencyKey } = {},
    ) => {
      if (!advisory || !pkg || !expiresAt || !reason) {
        throw new TypeError(
          "Waiver requires advisory, package, expiresAt, and reason.",
        );
      }
      return omegaJson(deploymentSettingsRoutes.vulnerabilityWaivers(id), {
        method: "POST",
        json: { advisory, package: pkg, expiresAt, reason },
        headers: keyed(idempotencyKey, "waiver"),
      }).then(unwrapDeployment);
    },

    deleteVulnerabilityWaiver: (id, waiverId) =>
      omegaJson(deploymentSettingsRoutes.vulnerabilityWaiver(id, waiverId), {
        method: "DELETE",
      }).then(unwrapDeployment),

    listAlerts: (id) =>
      omegaJson(deploymentSettingsRoutes.alerts(id)).then(
        (body) => body?.alerts ?? [],
      ),

    listAlertNotificationTargets: (id) =>
      omegaJson(deploymentSettingsRoutes.alertNotificationTargets(id)).then(
        (body) => body?.targets ?? body?.notificationTargets ?? [],
      ),

    createAlert: (id, input, { idempotencyKey } = {}) => {
      if (!input || typeof input !== "object") {
        throw new TypeError("Alert rule input is required.");
      }
      return omegaJson(deploymentSettingsRoutes.alerts(id), {
        method: "POST",
        json: input,
        headers: keyed(idempotencyKey, "alert"),
      });
    },

    deleteAlert: (id, ruleId) =>
      omegaJson(deploymentSettingsRoutes.alert(id, ruleId), {
        method: "DELETE",
      }),

    // --- Cron jobs, deploy hooks, run notices & notifications ---
    listCronJobs: (id) =>
      omegaJson(deploymentSettingsRoutes.cronJobs(id)).then(
        (body) => body?.jobs ?? [],
      ),

    createCronJob: (id, input, { idempotencyKey } = {}) => {
      if (!input || typeof input !== "object" || !input.schedule || !input.path) {
        throw new TypeError("Cron job requires schedule and path.");
      }
      return omegaJson(deploymentSettingsRoutes.cronJobs(id), {
        method: "POST",
        json: input,
        headers: keyed(idempotencyKey, "cron"),
      });
    },

    updateCronJob: (id, jobId, patch) =>
      omegaJson(deploymentSettingsRoutes.cronJob(id, jobId), {
        method: "PATCH",
        json: patch,
      }),

    deleteCronJob: (id, jobId) =>
      omegaJson(deploymentSettingsRoutes.cronJob(id, jobId), {
        method: "DELETE",
      }),

    runCronJob: (id, jobId) =>
      omegaJson(deploymentSettingsRoutes.cronJobRun(id, jobId), {
        method: "POST",
      }),

    listCronRuns: (id, jobId) =>
      omegaJson(deploymentSettingsRoutes.cronJobRuns(id, jobId)).then(
        (body) => body?.runs ?? [],
      ),

    listDeployHooks: (id) =>
      omegaJson(deploymentSettingsRoutes.deployHooks(id)).then(
        (body) => body?.hooks ?? [],
      ),

    createDeployHook: (id, { name } = {}) => {
      if (typeof name !== "string" || !name.trim()) {
        throw new TypeError("Deploy hook name is required.");
      }
      return omegaJson(deploymentSettingsRoutes.deployHooks(id), {
        method: "POST",
        json: { name: name.trim() },
      });
    },

    rotateDeployHook: (id, hookId) =>
      omegaJson(deploymentSettingsRoutes.deployHookRotate(id, hookId), {
        method: "POST",
      }),

    revokeDeployHook: (id, hookId) =>
      omegaJson(deploymentSettingsRoutes.deployHook(id, hookId), {
        method: "DELETE",
      }),

    listRunNotices: (id, { cursor = null, limit = 50 } = {}) =>
      omegaJson(deploymentSettingsRoutes.runNotices(id), {
        query: {
          limit,
          ...(cursor ? { cursor } : {}),
        },
      }).then((body) => ({
        notices: Array.isArray(body?.notices) ? body.notices : [],
        nextCursor: body?.nextCursor ?? null,
      })),

    listNotifications: (id) =>
      omegaJson(deploymentSettingsRoutes.notifications(id)).then((body) => ({
        rules: Array.isArray(body?.notifications) ? body.notifications : [],
        targetKinds: body?.targetKinds ?? [],
      })),

    createNotification: (id, input, { idempotencyKey } = {}) => {
      if (!input || typeof input !== "object") {
        throw new TypeError("Notification rule input is required.");
      }
      return omegaJson(deploymentSettingsRoutes.notifications(id), {
        method: "POST",
        json: input,
        headers: keyed(idempotencyKey, "notify"),
      });
    },

    deleteNotification: (id, ruleId) =>
      omegaJson(deploymentSettingsRoutes.notification(id, ruleId), {
        method: "DELETE",
      }),

    // --- The Slack workspace that messages about deployments go to ---
    getNoticeSlack: () =>
      omegaJson(deploymentSettingsRoutes.noticeSlack()).then(noticeSlackOf),

    /** The token goes out once, in the body; no answer has it. */
    connectNoticeSlack: ({ botToken } = {}) => {
      if (typeof botToken !== "string" || !botToken) {
        throw new TypeError("Bot token is required.");
      }
      return omegaJson(deploymentSettingsRoutes.noticeSlack(), {
        method: "PUT",
        json: { botToken },
      }).then(noticeSlackOf);
    },

    disconnectNoticeSlack: () =>
      omegaJson(deploymentSettingsRoutes.noticeSlack(), {
        method: "DELETE",
      }).then(noticeSlackOf),

    listNoticeSlackChannels: () =>
      omegaJson(deploymentSettingsRoutes.noticeSlackChannels()).then((body) =>
        requireList(body, "channels"),
      ),

    // --- GitHub source & previews ---
    getGithubSource: (id) =>
      omegaJson(deploymentSettingsRoutes.githubSource(id)),

    connectGithubSource: (id, payload, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.githubSource(id), {
        method: "PUT",
        json: payload,
        ...(idempotencyKey ? { headers: keyed(idempotencyKey, "gh") } : {}),
      }),

    /** The accounts that have the GitHub App and are open to this workspace. */
    listGithubInstallations: () =>
      omegaJson(deploymentSettingsRoutes.githubInstallations()).then(
        (body) => ({
          configured: body?.configured !== false,
          installations:
            body?.configured === false
              ? []
              : requireList(body, "installations"),
        }),
      ),

    /** One page of the repositories that the App may see in an account. */
    listGithubRepos: (installationId, { cursor = null } = {}) =>
      omegaJson(deploymentSettingsRoutes.githubRepos(installationId), {
        query: { cursor },
      }).then((body) => ({
        repos: requireList(body, "repos"),
        nextCursor: body.nextCursor ?? null,
      })),

    disconnectGithubSource: (id) =>
      omegaJson(deploymentSettingsRoutes.githubSource(id), {
        method: "DELETE",
      }),

    rotateGithubWebhookSecret: (id, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.githubWebhookSecret(id), {
        method: "POST",
        json: {},
        headers: keyed(idempotencyKey, "gh-secret"),
      }),

    /** Tries the newest pushed commit that is not live at once; answers the source. */
    retryGithubSource: (id) =>
      omegaJson(deploymentSettingsRoutes.githubRetry(id), { method: "POST" }),

    getPreviewSettings: (id) =>
      omegaJson(deploymentSettingsRoutes.previewSettings(id)),

    updatePreviewSettings: (id, { enabled, secrets, maxOpen } = {}) =>
      omegaJson(deploymentSettingsRoutes.previews(id), {
        method: "PUT",
        json: {
          enabled: Boolean(enabled),
          secrets: secrets === "inherit" ? "inherit" : "none",
          maxOpen: positiveInt(Number(maxOpen), "maxOpen"),
        },
      }),

    listPreviews: (id) =>
      omegaJson(deploymentSettingsRoutes.previews(id)).then(
        (body) => body?.previews ?? [],
      ),

    deletePreview: (id, prNumber) =>
      omegaJson(deploymentSettingsRoutes.preview(id, prNumber), {
        method: "DELETE",
      }),

    // --- Prometheus metrics push ---
    getMetricsPush: (id) =>
      omegaJson(deploymentSettingsRoutes.metricsPush(id)),

    updateMetricsPush: (id, { url, headerName, token } = {}) => {
      if (typeof url !== "string" || !url.trim()) {
        throw new TypeError("Metrics push URL is required.");
      }
      const json = {
        url: url.trim(),
        ...(headerName ? { headerName } : {}),
        ...(token ? { token } : {}),
      };
      return omegaJson(deploymentSettingsRoutes.metricsPush(id), {
        method: "PUT",
        json,
      });
    },

    deleteMetricsPush: (id) =>
      omegaJson(deploymentSettingsRoutes.metricsPush(id), {
        method: "DELETE",
      }),

    // --- Activity events, usage, live/revision metrics & revision utilities ---
    getActivityEvents: (id) =>
      omegaJson(deploymentSettingsRoutes.events(id)).then((body) => ({
        events: Array.isArray(body?.events) ? body.events : [],
        verified: body?.integrity?.verified ?? body?.verified ?? null,
      })),

    getUsage: (id, { from, to } = {}) =>
      omegaJson(deploymentSettingsRoutes.usage(id), {
        query: {
          ...(from ? { from } : {}),
          ...(to ? { to } : {}),
        },
      }),

    getMetrics: (id, { minutes = 60 } = {}) =>
      omegaJson(deploymentSettingsRoutes.metrics(id), {
        query: { minutes },
      }),

    getRevisionMetrics: (id, { minutes = 60 } = {}) =>
      omegaJson(deploymentSettingsRoutes.revisionMetrics(id), {
        query: { minutes },
      }),

    rebuildRevision: (
      id,
      revision,
      { expectedRevision } = {},
      { idempotencyKey } = {},
    ) =>
      omegaJson(deploymentSettingsRoutes.revisionRebuild(id, revision), {
        method: "POST",
        json: {
          expectedRevision: positiveInt(
            expectedRevision ?? revision,
            "expectedRevision",
          ),
        },
        headers: keyed(idempotencyKey, "rebuild"),
      }).then(unwrapDeployment),

    cancelRevision: (id, revision, { idempotencyKey } = {}) =>
      omegaJson(deploymentSettingsRoutes.revisionCancel(id, revision), {
        method: "POST",
        headers: keyed(idempotencyKey, "cancel"),
      }).then(unwrapDeployment),

    getRevisionSbom: (id, revision, { format = "cyclonedx" } = {}) =>
      omegaJson(deploymentSettingsRoutes.revisionSbom(id, revision), {
        query: { format },
      }),

    compareRevisions: (id, fromRev, toRev) =>
      omegaJson(deploymentSettingsRoutes.revisionCompare(id, fromRev, toRev)),
  };
}
