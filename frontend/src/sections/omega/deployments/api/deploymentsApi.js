import { isRouteRefusedByGateway } from "src/sections/omega/sandboxes/lib/routeCapabilities";
import {
  omegaFetch as sharedOmegaFetch,
  omegaJson as sharedOmegaJson,
  openOmegaStream as sharedOpenOmegaStream,
  requireList,
} from "src/sections/omega/shared";

import { toBase64 } from "../lib/bundle";
import { normalizeTracing } from "../lib/scalingTracing";
import {
  createDeploymentSettingsApi,
  deploymentSettingsRoutes,
} from "./deploymentSettingsApi";
import { newIdempotencyKey } from "./idempotency";

export { deploymentSettingsRoutes };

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
  metrics: (id) => `${ROOT}/${segment(id)}/metrics`,
  logs: (id) => `${ROOT}/${segment(id)}/logs`,
  revisions: (id) => `${ROOT}/${segment(id)}/revisions`,
  invoke: (id) => `${ROOT}/${segment(id)}/invoke`,
  token: (id) => `${ROOT}/${segment(id)}/access-token`,
  rollback: (id, revision) => {
    if (!Number.isSafeInteger(revision) || revision < 1)
      throw new TypeError("A revision is a positive integer.");
    return `${ROOT}/${segment(id)}/revisions/${revision}/rollback`;
  },
  stop: (id) => `${ROOT}/${segment(id)}/stop`,
  resume: (id) => `${ROOT}/${segment(id)}/resume`,
  suspend: (id) => `${ROOT}/${segment(id)}/suspend`,
  unsuspend: (id) => `${ROOT}/${segment(id)}/unsuspend`,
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
  observe: (id) => `${ROOT}/${segment(id)}/observe`,
};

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
 * The create-time Observe setting for the wizard's tracing choice. EE applies
 * it directly to revision 1 (`parseCreateObserveSetting`, `observe-setting.ts`);
 * without it EE starts revision 1 with tracing and content capture enabled,
 * regardless of what Review showed. Content is captured only while tracing is
 * enabled, and preserves a redeployed deployment's stored setting.
 */
export function observeSettingOf(tracing) {
  const normalized = normalizeTracing(tracing);
  const rawCapture =
    tracing &&
    typeof tracing === "object" &&
    typeof tracing.captureContent === "boolean"
      ? tracing.captureContent
      : normalized.captureContent;
  return {
    enabled: normalized.enabled,
    captureContent: normalized.enabled && rawCapture !== false,
  };
}

function serializeObserve(observe, tracing) {
  if (
    observe &&
    typeof observe === "object" &&
    typeof observe.enabled === "boolean"
  ) {
    const enabled = observe.enabled;
    const captureContent =
      typeof observe.captureContent === "boolean"
        ? enabled && observe.captureContent
        : enabled;
    return { enabled, captureContent };
  }
  if (tracing && typeof tracing === "object") {
    return observeSettingOf(tracing);
  }
  return undefined;
}

/**
 * The `omega-deploy/1` create body for a bundle (lib/bundle.js) and settings.
 * Matches EE's strict `parseCreateRequest` (`additionalProperties: false`):
 * - `scaling` UI state maps to `scale: { min, max }` (no `scaling` root key).
 * - `tracing` / `observe` maps to create-time `observe: { enabled, captureContent }`
 *   (no `tracing` root key) so revision 1 starts with the setting shown in Review.
 *   EE sends the traces to the deployment's own project and wires that itself,
 *   so nothing about it goes into `env`.
 * - `keepEnv` names variables of an existing deployment that keep their value;
 *   sent only to an engine that offers it (lib/redeploy.js), as is `size`.
 */
export function createBody({
  name,
  bundle,
  env = {},
  keepEnv,
  secretRefs = [],
  studio,
  size,
  scale,
  scaling,
  observe,
  tracing,
}) {
  const normalizedScale = serializeScale(scale, scaling);
  const normalizedObserve = serializeObserve(observe, tracing);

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
    env: { ...env },
    ...(keepEnv ? { keepEnv: [...keepEnv].sort() } : {}),
    secretRefs: [...secretRefs].sort(),
    serve: { studio: studio !== false },
    ...(normalizedObserve ? { observe: normalizedObserve } : {}),
    ...(normalizedScale ? { scale: normalizedScale } : {}),
    ...(size ? { size } : {}),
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
  omegaFetch = sharedOmegaFetch,
  openOmegaStream = sharedOpenOmegaStream,
} = {}) {
  const settingsApi = createDeploymentSettingsApi({ omegaJson, omegaFetch });
  return {
    ...settingsApi,
    /** -> [summary] (newest first as EE lists them) */
    list: () =>
      omegaJson(deploymentRoutes.list()).then((body) =>
        requireList(body, "deployments"),
      ),
    /**
     * -> what the server itself allows (lib/useDeploymentLimits.js), or {} when
     * it does not say. Only `server` holds that: `limits` and the rest of the
     * answer are the table of the plan. A server that does not offer this path
     * does not say either. {} is kept for a while; an error is not, so the page
     * would ask again each time the person comes back to the tab.
     */
    limits: () =>
      omegaJson(deploymentRoutes.limits()).then(
        (body) => body?.server || {},
        (error) => {
          if (error?.status === 404 || isRouteRefusedByGateway(error))
            return {};
          throw error;
        },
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
    revisionsList: (id) =>
      omegaJson(deploymentRoutes.revisions(id)).then((body) => body?.revisions ?? []),
    /**
     * One real run of the live revision -> {status, ms, runId, output, error}.
     * `accessToken` only when the server holds no credential for the agent.
     * `onSend` is called when the request goes out: from then on it may run.
     */
    invokeEndpoint: (id, payload, { onSend } = {}) =>
      omegaJson(deploymentRoutes.invoke(id), {
        method: "POST",
        json: payload,
        ...(onSend ? { onSend } : {}),
      }),
    /** How the run {runId, accessToken?} stands, in the same shape; starts nothing. */
    testRun: (id, question) =>
      omegaJson(deploymentRoutes.invoke(id), {
        method: "POST",
        json: question,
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
    /**
     * -> detail. `keepConversations` asks the server to refuse a lower maximum
     * that would switch off a replica with conversations (lib/lowerMaximum.js).
     */
    updateScaling: (
      id,
      { min, max, expectedGeneration, keepConversations } = {},
      { idempotencyKey } = {},
    ) => {
      if (
        !Number.isSafeInteger(min) ||
        min < 0 ||
        !Number.isSafeInteger(max) ||
        max < 1 ||
        max < min
      ) {
        throw new TypeError(
          "Scaling bounds require non-negative integer min and max >= max(1, min).",
        );
      }
      if (!Number.isSafeInteger(expectedGeneration) || expectedGeneration < 0) {
        throw new TypeError("expectedGeneration must be a non-negative integer.");
      }
      return omegaJson(deploymentRoutes.scaling(id), {
        method: "PUT",
        json: {
          min,
          max,
          expectedGeneration,
          ...(keepConversations === true ? { keepConversations } : {}),
        },
        headers: keyed(idempotencyKey),
      }).then((body) => body?.deployment || body);
    },
    /** -> detail; the setting starts with `observe.appliesFromRevision`. */
    updateTracing: (
      id,
      { enabled, captureContent, expectedRevision },
      { idempotencyKey } = {},
    ) => {
      const key =
        typeof idempotencyKey === "string" && idempotencyKey.trim()
          ? idempotencyKey.trim()
          : newIdempotencyKey("observe");
      return omegaJson(deploymentRoutes.observe(id), {
        method: "PUT",
        json: { enabled, captureContent, expectedRevision },
        headers: keyed(key),
      }).then((body) => body?.deployment || body);
    },
    rollback: (
      id,
      revision,
      { expectedRevision, reason } = {},
      { idempotencyKey } = {},
    ) => {
      const text = typeof reason === "string" ? reason.trim() : "";
      return omegaJson(deploymentRoutes.rollback(id, revision), {
        method: "POST",
        json: text ? { expectedRevision, reason: text } : { expectedRevision },
        headers: keyed(idempotencyKey),
      });
    },
    /**
     * Shut the agent down and keep everything else: EE stops and removes every
     * container (`suspended` {at}) and wakes none until `start`. This is what
     * the page's Pause does. EE's `/stop` is a hold on calls and does not shut
     * the agent down.
     */
    pause: (id, { expectedRevision }, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.suspend(id), {
        method: "POST",
        json: { expectedRevision },
        headers: keyed(idempotencyKey),
      }),
    /** Start a paused agent again, on the revision it was paused on. */
    start: (id, { expectedRevision }, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.unsuspend(id), {
        method: "POST",
        json: { expectedRevision },
        headers: keyed(idempotencyKey),
      }),
    /** -> detail (`stopped` {at, reason}; the status stays as it was) */
    stop: (id, { reason } = {}, { idempotencyKey }) =>
      omegaJson(deploymentRoutes.stop(id), {
        method: "POST",
        json: reasonBody(reason),
        headers: keyed(idempotencyKey),
      }),
    /** Lift a stop made through the API. -> detail */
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
    /**
     * -> detail with the new `accessToken`, once. `overlapSeconds` says how
     * long the replaced token still works at a public address (0: it stops at
     * once); left out, EE keeps it for a day.
     */
    rotateToken: (id, { overlapSeconds, idempotencyKey }) =>
      omegaJson(deploymentRoutes.token(id), {
        method: "POST",
        ...(overlapSeconds === undefined ? {} : { json: { overlapSeconds } }),
        headers: keyed(idempotencyKey),
      }),
    /**
     * Delete a deployment. EE answers after a few seconds, finished or not:
     * `finished` is false while it is still removing things (the list already
     * hides the deployment then, and shows it again if the delete fails).
     */
    remove: (id, { idempotencyKey } = {}) =>
      omegaJson(deploymentRoutes.one(id), {
        method: "DELETE",
        ...(idempotencyKey ? { headers: keyed(idempotencyKey) } : {}),
      }).then((body) => ({ finished: Boolean(body?.deleted) })),
    /** -> { health, liveRevision } */
    health: (id) => omegaJson(deploymentRoutes.health(id)),
    /**
     * -> the last hour: `requests` {calls, errorRate (0 to 1), p50Ms, p95Ms},
     * or {available: false, reason} when this server cannot count calls.
     */
    metrics: (id) => omegaJson(deploymentRoutes.metrics(id)),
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
