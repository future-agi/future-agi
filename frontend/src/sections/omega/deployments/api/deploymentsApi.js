import {
  omegaJson as sharedOmegaJson,
  openOmegaStream as sharedOpenOmegaStream,
  requireList,
} from "src/sections/omega/shared";

import { toBase64 } from "../lib/bundle";
import { autoInjectedOtlpVars } from "../lib/scalingTracing";

/**
 * Client for EE's customer project deployments
 * (`omega-workspace-deployments/v1`; the create body is `omega-deploy/1`, the
 * same request `omega deploy --control-plane` sends), reached through the
 * Omega gateway at /omega/api. Every call rides the shared data layer (lane
 * platform): a fresh customer assertion per request, no host token, no
 * workspace headers. EE derives the tenant from the assertion.
 */
const ROOT = "/workspace/deployments";
const ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/;

const segment = (id) => {
  if (typeof id !== "string" || !ID.test(id) || id.includes("..")) {
    throw new TypeError(`Not a deployment id: ${JSON.stringify(id)}`);
  }
  return encodeURIComponent(id);
};

export const deploymentRoutes = {
  list: () => ROOT,
  one: (id) => `${ROOT}/${segment(id)}`,
  health: (id) => `${ROOT}/${segment(id)}/health`,
  logs: (id) => `${ROOT}/${segment(id)}/logs`,
  revisions: (id) => `${ROOT}/${segment(id)}/revisions`,
  invoke: (id) => `${ROOT}/${segment(id)}/invoke`,
  rollbackLive: (id) => `${ROOT}/${segment(id)}/rollback`,
  token: (id) => `${ROOT}/${segment(id)}/access-token`,
  rollback: (id, revision) => {
    if (!Number.isSafeInteger(revision) || revision < 1)
      throw new TypeError("A revision is a positive integer.");
    return `${ROOT}/${segment(id)}/revisions/${revision}/rollback`;
  },
  stop: (id) => `${ROOT}/${segment(id)}/stop`,
  resume: (id) => `${ROOT}/${segment(id)}/resume`,
  restart: (id) => `${ROOT}/${segment(id)}/restart`,
  redeploy: (id) => `${ROOT}/${segment(id)}/redeploy`,
  frameworks: () => `${ROOT}/frameworks`,
  limits: () => `${ROOT}/limits`,
  detect: () => `${ROOT}/detect`,
  addons: (id) => `${ROOT}/${segment(id)}/addons`,
  canary: (id) => `${ROOT}/${segment(id)}/canary`,
  canaryPromote: (id) => `${ROOT}/${segment(id)}/canary/promote`,
  canaryRollback: (id) => `${ROOT}/${segment(id)}/canary/rollback`,
  playgroundInvoke: (id) => `${ROOT}/${segment(id)}/playground/invoke`,
  scaling: (id) => `${ROOT}/${segment(id)}/scaling`,
  tracing: (id) => `${ROOT}/${segment(id)}/tracing`,
  observe: (id) => `${ROOT}/${segment(id)}/observe`,
};

function ensureIdempotencyKey(idempotencyKey) {
  if (typeof idempotencyKey === "string" && idempotencyKey.trim()) {
    return idempotencyKey.trim();
  }
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * The workspace vault (EE `omega-workspace-credentials/v1`). Admins write,
 * everyone reads names only. A value goes in once and never comes back: no
 * reply of these routes carries it.
 */
const VAULT = "/workspace/credentials";
const vaultId = (id) => {
  if (typeof id !== "string" || !/^[A-Za-z0-9_.:-]{1,200}$/.test(id))
    throw new TypeError(`Not a credential id: ${JSON.stringify(id)}`);
  return id;
};

export const credentialRoutes = {
  list: () => VAULT,
  one: (id) => `${VAULT}/${vaultId(id)}`,
  rotate: (id) => `${VAULT}/${vaultId(id)}/rotate`,
};

function serializeScale(scale, scaling) {
  if (
    scale &&
    typeof scale === "object" &&
    Number.isSafeInteger(scale.min) &&
    Number.isSafeInteger(scale.max)
  ) {
    return { min: scale.min, max: scale.max };
  }
  if (scaling && typeof scaling === "object") {
    const rawMin = Number(scaling.minReplicas);
    const rawMax = Number(scaling.maxReplicas);
    if (Number.isFinite(rawMin) && Number.isFinite(rawMax)) {
      const min = Math.max(0, Math.trunc(rawMin));
      const max = Math.max(1, min, Math.trunc(rawMax));
      return { min, max };
    }
  }
  return undefined;
}

/**
 * The `omega-deploy/1` create body for a bundle (lib/bundle.js) and settings.
 * Matches EE's strict `parseCreateRequest` (`additionalProperties: false`):
 * - `scaling` UI state maps to `scale: { min, max }` (no `scaling` root key).
 * - Enabled `tracing` UI state injects `FI_*` OTLP env vars (no `tracing` root key).
 */
export function createBody({
  name,
  bundle,
  env = {},
  secretRefs = [],
  studio,
  scale,
  scaling,
  tracing,
}) {
  const mergedEnv = { ...env };
  for (const { key, value } of autoInjectedOtlpVars(tracing)) {
    // FI_PROJECT_NAME is reserved by EE's Observe relay injector on create;
    // Observe project binding is applied through the deployment tracing/observe endpoint.
    if (key === "FI_PROJECT_NAME") continue;
    if (!Object.prototype.hasOwnProperty.call(mergedEnv, key)) {
      mergedEnv[key] = value;
    }
  }
  const normalizedScale = serializeScale(scale, scaling);

  return {
    protocol: "omega-deploy/1",
    kind: "project",
    name,
    bundle: {
      format: "tar+gzip",
      sha256: bundle.sha256,
      contentSha256: bundle.contentSha256,
      size: bundle.size,
      data: toBase64(bundle.archive),
    },
    env: mergedEnv,
    secretRefs: [...secretRefs].sort(),
    serve: { studio: studio !== false },
    ...(normalizedScale ? { scale: normalizedScale } : {}),
  };
}

const keyed = (idempotencyKey) => {
  if (!idempotencyKey)
    throw new TypeError("This call needs an Idempotency-Key.");
  return { "Idempotency-Key": idempotencyKey };
};

const reasonBody = (reason) => {
  const text = typeof reason === "string" ? reason.trim() : "";
  return text ? { reason: text } : {};
};

/**
 * @param {{ omegaJson?: Function, openOmegaStream?: Function }} [deps]
 */
export function createDeploymentsApi({
  omegaJson = sharedOmegaJson,
  openOmegaStream = sharedOpenOmegaStream,
} = {}) {
  return {
    /** -> [summary] (newest first as EE lists them) */
    list: () =>
      omegaJson(deploymentRoutes.list()).then((body) =>
        requireList(body, "deployments"),
      ),
    /** -> detail (revisions newest first, history, health) */
    get: (id) =>
      omegaJson(deploymentRoutes.one(id)).then((body) => body?.deployment || body),
    /** -> detail; a new deployment's detail carries `accessToken` once */
    create: (input, { idempotencyKey } = {}) =>
      omegaJson(deploymentRoutes.list(), {
        method: "POST",
        json: input?.bundle ? createBody(input) : input,
        headers: idempotencyKey ? keyed(idempotencyKey) : {},
      }).then((body) => body?.deployment || body),
    logsList: (id) =>
      omegaJson(deploymentRoutes.logs(id)).then((body) => body?.logs ?? []),
    revisionsList: (id) =>
      omegaJson(deploymentRoutes.revisions(id)).then((body) => body?.revisions ?? []),
    invokeEndpoint: (id, payload) =>
      omegaJson(deploymentRoutes.invoke(id), {
        method: "POST",
        json: payload,
      }),
    playgroundInvoke: (id, payload) =>
      omegaJson(deploymentRoutes.invoke(id), {
        method: "POST",
        json: payload,
      }),
    canaryPromote: (id, payload = {}) =>
      omegaJson(deploymentRoutes.canaryPromote(id), {
        method: "POST",
        json: payload,
      }).then((body) => body?.deployment || body),
    canaryRollback: (id, payload = {}) =>
      omegaJson(deploymentRoutes.canaryRollback(id), {
        method: "POST",
        json: payload,
      }).then((body) => body?.deployment || body),
    redeployLive: (id, payload = {}) =>
      omegaJson(deploymentRoutes.redeploy(id), {
        method: "POST",
        json: payload,
      }).then((body) => body?.deployment || body),
    rollbackLive: (id, revision, reason, { expectedRevision, idempotencyKey } = {}) => {
      const parsedRev =
        typeof revision === "number"
          ? revision
          : Number.parseInt(String(revision).replace(/^[^0-9]*/, ""), 10);
      if (Number.isSafeInteger(parsedRev) && parsedRev >= 1) {
        return omegaJson(deploymentRoutes.rollback(id, parsedRev), {
          method: "POST",
          json: {
            ...(expectedRevision !== undefined ? { expectedRevision } : {}),
            ...(reason ? { reason } : {}),
          },
          headers: keyed(ensureIdempotencyKey(idempotencyKey)),
        }).then((body) => body?.deployment || body);
      }
      // POST {D}/rollback is not an admitted route: refuse instead of calling
      // it when the revision has no numeric id (OME-1937).
      return Promise.reject(
        new Error(
          `Cannot roll back: revision "${String(revision)}" has no revision number.`,
        ),
      );
    },
    updateScaling: (id, scaling, { idempotencyKey } = {}) =>
      omegaJson(deploymentRoutes.scaling(id), {
        method: "PUT",
        json: scaling,
        headers: keyed(ensureIdempotencyKey(idempotencyKey)),
      }).then((body) => body?.deployment || body),
    updateTracing: (id, tracing, { idempotencyKey } = {}) =>
      omegaJson(deploymentRoutes.observe(id), {
        method: "PUT",
        json: tracing,
        headers: keyed(ensureIdempotencyKey(idempotencyKey)),
      }).then((body) => body?.deployment || body),
    rollback: (
      id,
      revision,
      { expectedRevision, reason },
      { idempotencyKey },
    ) =>
      omegaJson(deploymentRoutes.rollback(id, revision), {
        method: "POST",
        json: reason ? { expectedRevision, reason } : { expectedRevision },
        headers: keyed(idempotencyKey),
      }),
    /** -> detail (status "stopped", `stopped` {at, by, reason}) */
    stop: (id, { reason } = {}, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.stop(id), {
        method: "POST",
        json: reasonBody(reason),
        headers: keyed(idempotencyKey),
      }),
    /** -> detail */
    resume: (id, { reason } = {}, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.resume(id), {
        method: "POST",
        json: reasonBody(reason),
        headers: keyed(idempotencyKey),
      }),
    restart: (id, { expectedRevision }, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.restart(id), {
        method: "POST",
        json: { expectedRevision },
        headers: keyed(idempotencyKey),
      }),
    /** `revisionId` is the revision number (a positive integer), as EE names it. */
    redeploy: (
      id,
      { revisionId, expectedRevision, keepTraffic },
      { idempotencyKey },
    ) => {
      if (!Number.isSafeInteger(revisionId) || revisionId < 1)
        throw new TypeError("A revision is a positive integer.");
      return omegaJson(deploymentRoutes.redeploy(id), {
        method: "POST",
        json: {
          revisionId,
          expectedRevision,
          ...(typeof keepTraffic === "boolean" ? { keepTraffic } : {}),
        },
        headers: keyed(idempotencyKey),
      });
    },
    rotateToken: (id, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.token(id), {
        method: "POST",
        headers: keyed(idempotencyKey),
      }),
    /** -> { id, name, containers, images, volume } */
    remove: (id) =>
      omegaJson(deploymentRoutes.one(id), { method: "DELETE" }).then(
        (b) => b.deleted,
      ),
    /** -> { health, liveRevision } */
    health: (id) => omegaJson(deploymentRoutes.health(id)),
    /**
     * Vault credentials a deployment can reference by name. Values never
     * leave EE; this lists names, kinds and status only.
     */
    credentials: () =>
      omegaJson(credentialRoutes.list()).then((body) =>
        requireList(body, "credentials"),
      ),
    /** -> the new credential's public record (no value). Admins only. */
    createCredential: ({ name, kind, secret }, { idempotencyKey }) =>
      omegaJson(credentialRoutes.list(), {
        method: "POST",
        json: { name, kind, secret },
        headers: keyed(idempotencyKey),
      }).then((b) => b.credential),
    /**
     * Replace a credential's value in one step: the old value stays in force
     * until EE commits the new one, and a refused rotation changes nothing.
     */
    rotateCredential: (id, { secret }, { idempotencyKey }) =>
      omegaJson(credentialRoutes.rotate(id), {
        method: "POST",
        json: { secret },
        headers: keyed(idempotencyKey),
      }).then((b) => b.credential),
    /** Revoke: the name stops resolving for every later start. */
    revokeCredential: (id, { idempotencyKey }) =>
      omegaJson(credentialRoutes.one(id), {
        method: "DELETE",
        headers: keyed(idempotencyKey),
      }).then((b) => b.deleted === true),
    /**
     * One log stream (SSE). `source` "build" (with `revision`, resumable by
     * `lastEventId` = seq) or "runtime" (followed, never stored).
     */
    logs: (id, { source, revision, tail, lastEventId, ...handlers }) =>
      openOmegaStream(deploymentRoutes.logs(id), {
        query: {
          source,
          ...(source === "build" && revision ? { revision } : {}),
          ...(source === "runtime" && tail !== undefined ? { tail } : {}),
        },
        lastEventId: lastEventId ?? null,
        // A build log resumes after its last seq; a runtime log is a fresh
        // tail on every connect, so reconnecting would repeat lines.
        resumable: source === "build",
        maxReconnects: 3,
        ...handlers,
      }),
  };
}
