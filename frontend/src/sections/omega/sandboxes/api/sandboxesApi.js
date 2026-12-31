import {
  CODING_AGENT_TEMPLATE_META,
  getTemplateCatalogMeta,
} from "./templateCatalog";
import {
  OmegaError,
  omegaFetch as sharedOmegaFetch,
  omegaJson as sharedOmegaJson,
  openOmegaStream as sharedOpenOmegaStream,
  requireList,
} from "src/sections/omega/shared";
import {
  isCustomerSafe,
  isStaleAssertion,
  isWaitRetry,
  retryAfterSeconds,
} from "src/sections/omega/shared/omegaReasons";
import {
  describeBody,
  OMEGA_STATE,
} from "src/sections/omega/shared/omegaStates";

import { sandboxMessageFacts } from "../lib/offStateCopy";
import { isSandboxesOff, SANDBOXES_UNAVAILABLE } from "../lib/offerCopy";
import { leftBefore, sayNotSent } from "../lib/notSent";
import { onlyHere } from "../lib/requestPlace";
import { readCommand, runKept } from "./keptCommands";

/**
 * Client for EE's customer-scoped sandboxes (`omega-workspace-sandboxes/v1`),
 * reached through the Omega gateway at /omega/api. Every call rides the shared
 * data layer: a fresh customer assertion per request, no host
 * token, no workspace headers. The tenant is derived by EE from the assertion,
 * never from anything this client sends.
 */
const ROOT = "/workspace/sandboxes";

/** Shown when a code/exec stream closes before the sandbox reports an exit status. */
export const INCOMPLETE_RUN_MESSAGE =
  "The run stream ended before the sandbox reported an exit status, so the result is unknown.";

const segment = (value) => {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError("Sandbox ids must be non-empty strings.");
  }
  return encodeURIComponent(value);
};

/** `a/b c.txt` -> `a/b%20c.txt`: each path segment encoded, separators kept. */
export function encodeFilePath(relPath) {
  const parts = String(relPath || "")
    .split("/")
    .filter((part) => part.length > 0);
  if (parts.length === 0) throw new TypeError("A file path is required.");
  if (parts.some((part) => part === "." || part === "..")) {
    throw new TypeError("File paths may not contain . or .. segments.");
  }
  return parts.map(encodeURIComponent).join("/");
}

export const sandboxRoutes = {
  list: () => ROOT,
  settings: () => `${ROOT}/settings`,
  one: (id) => `${ROOT}/${segment(id)}`,
  lifecycle: (id, verb) => `${ROOT}/${segment(id)}/${verb}`,
  exec: (id) => `${ROOT}/${segment(id)}/exec`,
  code: (id) => `${ROOT}/${segment(id)}/code`,
  codeRestart: (id) =>
    `${ROOT}/${segment(id)}/code/contexts/default/restart`,
  commands: (id) => `${ROOT}/${segment(id)}/processes`,
  commandOutput: (id, execId) =>
    `${ROOT}/${segment(id)}/processes/${segment(execId)}/logs`,
  cancel: (id, execId) =>
    `${ROOT}/${segment(id)}/exec/${segment(execId)}/cancel`,
  files: (id) => `${ROOT}/${segment(id)}/files`,
  filesWatch: (id) => `${ROOT}/${segment(id)}/files/watch`,
  file: (id, relPath) =>
    `${ROOT}/${segment(id)}/files/${encodeFilePath(relPath)}`,
  download: (id, relPath) =>
    `${ROOT}/${segment(id)}/download/${encodeFilePath(relPath)}`,
  upload: (id, relPath) =>
    `${ROOT}/${segment(id)}/upload/${encodeFilePath(relPath)}`,
  folder: (id, relPath) =>
    `${ROOT}/${segment(id)}/folders/${encodeFilePath(relPath)}`,
  move: (id) => `${ROOT}/${segment(id)}/move`,
  snapshots: (id) => `${ROOT}/${segment(id)}/snapshots`,
  snapshotOne: (id, snapshotId) =>
    `${ROOT}/${segment(id)}/snapshots/${segment(snapshotId)}`,
  restore: (id, snapshotId) =>
    `${ROOT}/${segment(id)}/snapshots/${segment(snapshotId)}/restore`,
  activity: (id) => `${ROOT}/${segment(id)}/activity`,
  fork: (id) => `${ROOT}/${segment(id)}/fork`,
  metrics: (id) => `${ROOT}/${segment(id)}/metrics`,
  channelToken: (id) => `${ROOT}/${segment(id)}/channel/token`,
  services: (id) => `${ROOT}/${segment(id)}/services`,
  serviceStop: (id, serviceId) =>
    `${ROOT}/${segment(id)}/services/${segment(serviceId)}/stop`,
  serviceLogs: (id, serviceId) =>
    `${ROOT}/${segment(id)}/services/${segment(serviceId)}/logs`,
  servicePreviewToken: (id, serviceId) =>
    `${ROOT}/${segment(id)}/services/${segment(serviceId)}/preview-token`,
  networkPolicy: (id) => `${ROOT}/${segment(id)}/network-policy`,
  volumes: () => `${ROOT}/volumes`,
  resize: (id) => `${ROOT}/${segment(id)}/resize`,
  downloadUrl: (id) => `${ROOT}/${segment(id)}/files/download-url`,
  images: () => `${ROOT}/images`,
  imageBuild: () => `${ROOT}/images/build`,
  imageOne: (imageId) => `${ROOT}/images/${segment(imageId)}`,
  imageTag: (imageId) => `${ROOT}/images/${segment(imageId)}/tag`,
  imageWarm: (imageId) => `${ROOT}/images/${segment(imageId)}/warm`,
  warmPool: () => `${ROOT}/warm-pool`,
  warmPoolPolicy: () => `${ROOT}/warm-pool/policy`,
  authProxy: (id) => `${ROOT}/${segment(id)}/auth-proxy`,
  authProxyForward: (id) => `${ROOT}/${segment(id)}/auth-proxy/forward`,
};

/** The 404 codes that mean "no environments here" (see `environments`). */
const NO_ENVIRONMENTS = new Set(["not_found", "product_not_admitted"]);

/** A fresh key per upload, so a re-sent PUT (after a stale assertion) is safe to retry. */
const uploadKey = () =>
  globalThis.crypto?.randomUUID?.() ??
  `upload-${Date.now()}-${Math.random().toString(16).slice(2)}`;

const keyFor = (value) => value.trim().toLowerCase().replace(/\.$/, "");
const STOCK_OFF = new Set(
  [
    "Sandboxes are not enabled on this deployment.",
    "Sandboxes aren't set up on this deployment.",
    "Sandboxes aren't set up.",
    "Sandboxes aren't available on this deployment.",
    "Sandboxes are not available on this deployment.",
    "Sandboxes are off on this deployment.",
    "Sandboxes are unavailable on this deployment.",
    "Sandboxes aren't available right now.",
  ].map(keyFor),
);
const FAMILIES = new Map(
  [
    ["Sandboxes are paused during an upgrade.", "upgrade"],
    [
      "Sandboxes are turned off on this deployment during an upgrade.",
      "upgrade",
    ],
    ["Sandboxes are paused for maintenance.", "maintenance"],
    ["Your plan includes no sandboxes.", "plan"],
    [
      "Sandboxes need file storage and account services, and neither is connected.",
      "artifact_store",
    ],
    [
      "Sandboxes need the artifact store and the accounts plane; this deployment has neither wired.",
      "artifact_store",
    ],
    ["product_withheld", "product_withheld"],
    // EE's machine-readable cause for a sandbox-machine-only deployment.
    ["sandbox_machine_required", "remote_only"],
    [
      "Sandboxes are off on this deployment. An operator enables them with OMEGA_WORKSPACE_SANDBOXES=1 and a container sandbox binding.",
      "disabled_config",
    ],
    [
      "Sandboxes need this deployment's container sandbox binding (OMEGA_CONTAINER_SANDBOX=1); none is bound.",
      "no_container_binding",
    ],
    ["No container binding.", "no_container_binding"],
    [
      "Sandboxes are not available on this deployment right now: its sandbox machine is not ready. Try again later. The reason is in the server log for an operator.",
      "remote_not_ready",
    ],
    [
      "Sandboxes are not available on this deployment: it runs sandboxes on its sandbox machine only, and builds no local container engine.",
      "remote_only",
    ],
    [
      "Sandboxes need the accounts plane; this deployment has none wired.",
      "accounts_plane",
    ],
    [
      "Sandboxes are off: a cloud-only Console daemon does not send sandboxes to a sandbox machine. Leave OMEGA_CLOUD_ONLY unset on a Console whose sandboxes run on one.",
      "cloud_only_conflict",
    ],
    [
      "Sandboxes are off: a daemon either is a sandbox host or sends its sandboxes to one, not both. Remove one set of settings.",
      "both_roles_conflict",
    ],
    [
      "Sandboxes are unavailable on this deployment right now: part of the sandbox service could not start. The reason is in the server log for an operator.",
      "runtime_config",
    ],
    [
      "Sandboxes are unavailable on this deployment: the sandbox host's one-use key store could not be opened. The reason is in the server log for an operator.",
      "runtime_config",
    ],
    [
      "Sandboxes are unavailable on this deployment: the warm pool's claims could not be read. The reason is in the server log for an operator.",
      "runtime_config",
    ],
    [
      "Sandboxes are unavailable on this deployment: the sandbox runtime could not be configured. The reason is in the server log for an operator.",
      "runtime_config",
    ],
    [
      "Sandboxes are unavailable on this deployment: the sandbox snapshot store could not be configured. The reason is in the server log for an operator.",
      "runtime_config",
    ],
  ].map(([text, family]) => [keyFor(text), family]),
);
const RUNTIME_CONFIG_PREFIXES = [
  "sandboxes are off: ",
  "omega_workspace_sandbox_network must be ",
];
const SERVICE_BOILERPLATE = new Set(
  [
    "Service unavailable.",
    "503 Service unavailable.",
    "Omega isn't responding right now. Try again in a moment.",
  ].map(keyFor),
);
const NETWORK_ON = new Set([
  "egress_firewall_missing",
  "runsc_required",
  "sandbox_network_posture",
]);
const SANDBOX_MACHINE = new Set([
  "sandbox_host_unreachable",
  "sandbox_host_failed",
  "sandbox_host_refused",
]);
const RECORD_NOT_FOUND = new Set(["route_not_in_manifest", "path_refused"]);
const SCOPE_SIGNALS = new Set([
  "assertion_invalid",
  "assertion_expired",
  "assertion_replayed",
  "role_out_of_date",
  "identity_not_connected",
  "host_delegation_scope_denied",
  "host_delegation_scope_unavailable",
  "unauthenticated",
  "unauthorized",
  "omega_assertion_rejected",
  "omega_assertion_required",
  "omega_session_unavailable",
  "omega_scope_mismatch",
  "omega_role_not_permitted",
  "omega_viewer_not_admitted",
  "role_below_floor",
  "scope_pivot",
  "expired_assertion",
  "replayed_assertion",
]);
const VERSION = /^v?\d{1,5}(?:\.\d{1,5}){1,3}(?:[-+][a-z0-9.-]{1,24})?$/i;
const safeVersion = (value) =>
  typeof value === "string" && value === value.trim() && VERSION.test(value)
    ? value
    : null;

const object = (value) =>
  value && typeof value === "object" && !Array.isArray(value) ? value : null;
const slot = (kind = "absent", family = null) => ({ kind, family });
const stockOrAbsent = ({ kind }) =>
  kind === "absent" || kind === "blank" || kind === "stock";
const failure = (kind, retryAfter = null) => ({ kind, retryAfter });
const factsFor = (operation, origin, status = null) => ({
  operation,
  origin,
  status,
  marker: null,
  reason: slot(),
  message: slot(),
  reasonAuthority: null,
  reasonFamily: null,
  diagnostic: null,
  record: null,
  settingsDenial: null,
  create: operation === "create" ? "local" : null,
  failure: null,
});

function classify(
  value,
  canMask = false,
  key = typeof value === "string" ? keyFor(value) : null,
) {
  if (value == null) return slot();
  if (typeof value !== "string") return slot("unreadable");
  if (!key && !value.trim()) return slot("blank");
  const family =
    FAMILIES.get(key) ??
    (key.includes("runs sandboxes on its sandbox machine only")
      ? "remote_only"
      : RUNTIME_CONFIG_PREFIXES.some((prefix) => key.startsWith(prefix))
        ? "runtime_config"
        : null);
  if (family) return slot("canonical", family);
  if (STOCK_OFF.has(key)) return slot("stock");
  // The shared 409/503 off-code presentation uses COPY1 without name allowances.
  return slot(canMask && !isCustomerSafe(value) ? "masked" : "nonstock");
}

function selectSlot(...values) {
  // Like describeBody, skip empty strings in favor of later populated slots,
  // but keep a malformed earlier slot (or a final observed blank) as evidence.
  return (
    values.find((value) => value != null && value !== "") ??
    (values.includes("") ? "" : null)
  );
}

function chooseAuthority(facts) {
  const { reason, message } = facts;
  if (reason.family && message.family && reason.family !== message.family) {
    facts.reasonAuthority = "conflict";
  } else if (reason.family) {
    facts.reasonAuthority = "reason";
    facts.reasonFamily = reason.family;
  } else if (stockOrAbsent(reason) && message.family) {
    facts.reasonAuthority = "message";
    facts.reasonFamily = message.family;
  } else {
    facts.reasonAuthority =
      stockOrAbsent(reason) && stockOrAbsent(message)
        ? "stock-or-absent"
        : "unresolved";
  }
}

function capsFacts(operation, body) {
  const facts = factsFor(operation, "http", 200);
  const refusal = body.caps?.createRefusal;
  if (
    refusal == null ||
    refusal === "" ||
    (typeof refusal === "object" && Object.keys(refusal).length === 0)
  )
    return facts;

  if (
    refusal.code === SANDBOXES_UNAVAILABLE &&
    (refusal.field == null || refusal.field === "deployment")
  ) {
    facts.marker = "deployment-off";
    // EE names the cause (`cause`, such as sandbox_machine_required) when it
    // has one; an older EE only words it in `reason`.
    const byCause = classify(refusal.cause);
    facts.reason =
      byCause.kind === "canonical" ? byCause : classify(refusal.reason);
    chooseAuthority(facts);
  } else {
    facts.marker = "other-create-refusal";
  }
  return facts;
}

// Mirror the shared client's JSON/error parsing for code reconciliation and
// retry detection. Only safe facts leave this clone inspection.
async function inspectErrorAnswer(response, retrySafe) {
  const { status } = response;
  const isJson = response.headers.get("content-type")?.includes("json");
  let parsed = null;
  let validJson = false;
  try {
    const text = await response.clone().text();
    if (text && isJson) {
      try {
        parsed = JSON.parse(text);
        validJson = true;
      } catch {
        parsed = { message: text };
      }
    } else if (text) {
      parsed = text;
    }
  } catch {
    // A failed body read has no described code, like the shared client's.
  }

  const { code, reason, message, rawDetail, detail } = describeBody(parsed);
  const stale = isStaleAssertion(status, code, reason, parsed);
  const wait = isWaitRetry(status, code, reason);
  const retry =
    retrySafe &&
    (stale ||
      (wait &&
        (retryAfterSeconds(response.headers.get("retry-after"), parsed) ?? 1) *
          1000 <=
          3000));
  const networkOn = NETWORK_ON.has(code) || NETWORK_ON.has(reason);
  const sessionOrScope =
    stale ||
    wait ||
    SCOPE_SIGNALS.has(code) ||
    SCOPE_SIGNALS.has(reason) ||
    isWaitRetry(status, reason, null);
  const off =
    (status === 409 || status === 503) &&
    code === SANDBOXES_UNAVAILABLE &&
    !networkOn &&
    !sessionOrScope &&
    !SANDBOX_MACHINE.has(reason);

  const record = validJson ? object(parsed) : null;
  const nested = object(record?.error);
  const messageValue = selectSlot(
    record?.message,
    object(record?.detail) ? null : record?.detail,
    nested?.message,
  );
  const reasonFact = record
    ? classify(
        selectSlot(
          record.reason,
          nested?.reason,
          rawDetail?.reason,
          record.cause,
          nested?.cause,
          rawDetail?.cause,
        ),
      )
    : slot("unreadable");
  const messageKey =
    typeof messageValue === "string" ? keyFor(messageValue) : null;
  const messageFact = record
    ? classify(messageValue, off, messageKey)
    : slot("unreadable");

  return {
    code,
    retry,
    networkOn,
    sessionOrScope,
    off,
    reason: reasonFact,
    message: messageFact,
    redactedMessage:
      (messageFact.kind === "masked" || messageFact.kind === "nonstock") &&
      !SERVICE_BOILERPLATE.has(messageKey),
    legacyMessage:
      status === 503 && isJson && validJson
        ? sandboxMessageFacts(message)
        : null,
    legacyJson503: status === 503 && isJson,
    recordRouteRefusal:
      RECORD_NOT_FOUND.has(code) ||
      (RECORD_NOT_FOUND.has(reason) &&
        (!sessionOrScope || code === "host_delegation_scope_denied")),
    recordPrivate:
      code === "role_forbidden" &&
      reason === "not_creator" &&
      detail.verb === "view",
  };
}

function sessionFailure(error) {
  if (error.state === OMEGA_STATE.REAUTH) return failure("reauth-required");
  if (error.state === OMEGA_STATE.SIGNED_OUT) return failure("signed-out");
  switch (error.code) {
    case "session_exchange_refused":
    case "omega_viewer_not_admitted":
      return failure("session-refused");
    case "invalid_session_exchange_response":
      return failure("session-invalid");
    case "session_exchange_throttled":
      return failure(
        "session-throttled",
        Number.isFinite(error.retryAfter) && error.retryAfter >= 0
          ? error.retryAfter
          : null,
      );
    case "session_exchange_unavailable":
      return failure(
        Number.isInteger(error.status) &&
          error.status >= 100 &&
          error.status <= 599
          ? "session-unavailable"
          : "network",
      );
    default:
      return null;
  }
}

function readFailure(facts, error) {
  if (facts.status === 504) return failure("http-504");
  if (facts.status === 401) return failure("sign-in-unconfirmed");
  if (
    error.code === "omega_remote_timeout" ||
    error.name === "TimeoutError" ||
    error.state === "timeout"
  )
    return failure("timeout");
  if (facts.origin === "transport")
    return failure(
      globalThis.navigator?.onLine === false ? "offline" : "network",
    );
  return failure("other");
}

function errorFacts(
  operation,
  error,
  { sent, candidate, answer, mintFailure },
) {
  const finalHttp =
    candidate &&
    answer &&
    !answer.retry &&
    candidate.status === error.status &&
    answer.code === (error.code ?? null);
  // This particular mint code is also used by the gateway.
  const session = finalHttp ? null : mintFailure;
  if (!finalHttp || session) {
    const facts = factsFor(
      operation,
      session ? "session" : sent && !candidate ? "transport" : "unverified",
    );
    if (operation !== "create")
      facts.failure = session ?? readFailure(facts, error);
    return facts;
  }

  const { status } = candidate;
  const facts = factsFor(operation, "http", status);
  facts.reason = answer.reason;
  facts.message = answer.message;
  if (answer.off) chooseAuthority(facts);

  if (operation === "create") {
    if (answer.networkOn) facts.create = "network-on-only";
    else if (answer.off && facts.reasonFamily) {
      facts.marker = "deployment-off";
      facts.create = "full-scope";
    } else if (status === 503) facts.create = "bare-503";
    return facts;
  }

  if (answer.off) {
    facts.marker = "deployment-off";
    if (status === 503 && !facts.reasonFamily) {
      facts.diagnostic = {
        status,
        version: safeVersion(error.version),
        redactedMessage: answer.redactedMessage,
      };
    }
    return facts;
  }

  if (operation === "record") {
    if (
      (status === 404 && !answer.sessionOrScope) ||
      (status === 403 && answer.recordRouteRefusal)
    )
      facts.record = "not-found";
    else if (status === 403 && answer.recordPrivate && !answer.sessionOrScope)
      facts.record = "private";
    if (facts.record) return facts;
  }
  if (
    !answer.sessionOrScope &&
    operation === "settings" &&
    status === 403 &&
    (answer.code === null ||
      answer.code === "role_forbidden" ||
      answer.code === "forbidden")
  )
    facts.settingsDenial = "possible-role-denial";
  facts.failure = readFailure(facts, error);
  return facts;
}

function isPrototypeBuild() {
  try {
    const env = import.meta?.env;
    return (
      env?.VITE_OMEGA_PROTOTYPE_BUILD === "1" ||
      env?.VITE_OMEGA_PROTOTYPE_BUILD === "true"
    );
  } catch {
    return false;
  }
}

/** The header that lets a write replace only the file that was read. */
function onlyOver(file) {
  if (file === null) return { "If-None-Match": "*" };
  return file?.version ? { "If-Match": `"${file.version}"` } : undefined;
}

/**
 * @param {{ omegaJson?: Function, omegaFetch?: Function, openOmegaStream?: Function, prototypeBuild?: boolean }} [deps]
 */
export function createSandboxesApi({
  omegaJson: request = sharedOmegaJson,
  omegaFetch = sharedOmegaFetch,
  openOmegaStream = sharedOpenOmegaStream,
  prototypeBuild = isPrototypeBuild(),
} = {}) {
  const omegaJson = async (path, init) => {
    // The client sends a request with an Idempotency-Key again by itself. When
    // it gets no sign-in key for that, the first send has left all the same.
    let left = false;
    const watched = init?.headers?.["Idempotency-Key"]
      ? {
          ...init,
          onSend: () => {
            init.onSend?.();
            left = true;
          },
        }
      : init;
    try {
      return await (watched ? request(path, watched) : request(path));
    } catch (error) {
      if ((init?.method ?? "GET") === "GET") throw error;
      throw left ? leftBefore(error) : sayNotSent(error);
    }
  };
  // Creates, restores and snapshots carry an Idempotency-Key when the caller
  // gives one, so a retry after a lost reply replays EE's first answer
  // instead of starting a second container.
  const postOptions = (json, idempotencyKey) => ({
    method: "POST",
    ...(json ? { json } : {}),
    ...(idempotencyKey
      ? { headers: { "Idempotency-Key": idempotencyKey } }
      : {}),
  });
  const post = (path, json, idempotencyKey) =>
    omegaJson(path, postOptions(json, idempotencyKey));

  const openStream = (path, options) =>
    openOmegaStream(path, {
      ...options,
      ...(omegaFetch !== sharedOmegaFetch ? { omegaFetch } : {}),
    });

  const observe = async (operation, path, options) => {
    let sent = 0;
    let candidate = null;
    const retrySafe =
      options.method !== "POST" ||
      Boolean(options.headers?.["Idempotency-Key"]);
    const cancelled = (error) =>
      options.signal?.aborted ||
      error.name === "AbortError" ||
      error.name === "CancelledError";
    let data;
    try {
      data = await omegaJson(path, {
        ...options,
        onSend() {
          options.onSend?.();
          sent += 1;
          candidate = null;
        },
        onAnswer(response) {
          if (!sent) return;
          candidate = {
            status: response.status,
            inspection: response.ok
              ? null
              : inspectErrorAnswer(response, sent === 1 && retrySafe).catch(
                  () => null,
                ),
          };
        },
      });
    } catch (error) {
      if (!object(error) || cancelled(error)) throw error;
      const mintFailure = sessionFailure(error);
      const mayBeGatewayDenial =
        mintFailure?.kind === "session-refused" &&
        error.code === "omega_viewer_not_admitted";
      // A failed re-mint can displace the prior answer without another send.
      // Do not wait for that clone when a dedicated mint signal proves it.
      const answer =
        !mintFailure || mayBeGatewayDenial ? await candidate?.inspection : null;
      if (cancelled(error)) throw error;
      const facts = errorFacts(operation, error, {
        sent,
        candidate,
        answer,
        mintFailure,
      });
      if (
        operation !== "create" &&
        facts.origin === "http" &&
        answer.legacyJson503 &&
        isSandboxesOff(error)
      )
        error.sandboxMessage = answer.legacyMessage;
      error.sandboxesFacts = facts;
      throw error;
    }

    if ((operation === "list" || operation === "settings") && object(data)) {
      const shaped =
        operation === "list"
          ? normalizeSandboxListPayload(data, prototypeBuild)
          : data;
      if (candidate?.status === 200 && !candidate.inspection)
        return { ...shaped, facts: capsFacts(operation, shaped) };
      // This key belongs to the adapter, not an unverified response body.
      if (Object.prototype.hasOwnProperty.call(shaped, "facts")) {
        const { facts: _facts, ...unverified } = shaped;
        return unverified;
      }
      return shaped;
    }
    return data;
  };

  const read = (operation, path, signal) =>
    observe(operation, path, signal ? { signal } : {});



function normalizeSandboxRecord(sb, prototypeBuild = isPrototypeBuild()) {
  if (!sb || typeof sb !== "object" || !prototypeBuild) return sb;
  // Pass through EE or bare test records untouched when they don't use the
  // simplified { status, cpu, memoryGb } shape.
  if (sb.status === undefined && sb.cpu === undefined && sb.memoryGb === undefined) {
    return sb;
  }
  const rawState = String(sb.state || sb.status || "").toLowerCase();
  const state =
    rawState === "running" || rawState === "active"
      ? "active"
      : rawState === "stopped" || rawState === "paused" || rawState === "hibernated"
        ? "hibernated"
        : rawState === "destroyed" || rawState === "deleted"
          ? "destroyed"
          : sb.state || "active";
  const cpus = Number(sb.limits?.cpus ?? sb.cpu ?? 1);
  const memoryMb = Number(
    sb.limits?.memoryMb ?? (Number.isFinite(Number(sb.memoryGb)) ? Number(sb.memoryGb) * 1024 : 2048),
  );
  return {
    ...sb,
    state,
    status: sb.status || (state === "active" ? "Running" : "Stopped"),
    provider:
      sb.provider && typeof sb.provider === "object"
        ? sb.provider
        : { kind: typeof sb.provider === "string" ? sb.provider : "docker" },
    limits: sb.limits || { cpus, memoryMb, pidsLimit: 256 },
    lastActivityAt: sb.lastActivityAt || sb.updatedAt || sb.createdAt,
  };
}

function normalizeSandboxCaps(rawCaps, prototypeBuild = isPrototypeBuild()) {
  if (!rawCaps || typeof rawCaps !== "object" || !prototypeBuild) {
    return rawCaps;
  }
  // Preserve full EE caps verbatim so existing refusal/recovery contracts never drift.
  if (rawCaps.limits && rawCaps.idleTtlSeconds && Array.isArray(rawCaps.networkModes)) {
    return rawCaps;
  }
  if (rawCaps.canCreate !== true) return rawCaps;

  const rawImages = Array.isArray(rawCaps.images) ? rawCaps.images : [];
  const imageIds = rawImages
    .map((item) => (typeof item === "string" ? item : item?.id))
    .filter(Boolean);
  const templates = rawImages
    .map((item) => {
      const idOrImg = typeof item === "string" ? item : item?.id;
      if (!idOrImg) return null;
      const templateCatalogMeta = getTemplateCatalogMeta();
      const meta =
        templateCatalogMeta[idOrImg] ||
        (typeof item === "object" && item?.templateId === "coding-agent"
          ? CODING_AGENT_TEMPLATE_META
          : undefined);
      const label = (typeof item === "object" && item?.label) || meta?.name || idOrImg;
      return {
        id: meta?.id || idOrImg.replace(/[^a-z0-9-]+/gi, "-").toLowerCase(),
        name: label,
        image: idOrImg,
        description: meta?.summary || label,
        contents: meta?.contents || [label],
        sizeHint: meta?.sizeHint || "medium",
        available: true,
        refusedBy: null,
      };
    })
    .filter(Boolean);

  const rawProfiles = Array.isArray(rawCaps.profiles) ? rawCaps.profiles : [];
  const sizes = rawProfiles.length
    ? rawProfiles.map((p) => {
        const cpu = Number(p.cpu ?? 1);
        const memGb = Number(p.memoryGb ?? 2);
        return {
          id: p.id === "gpu-a10g" ? "xl" : p.id,
          profileId: p.id,
          label: p.label?.split(" (")[0] || p.id,
          cpus: cpu,
          memoryMb: Math.round(memGb * 1024),
          pidsLimit: 256,
          gpu: p.gpu || null,
          available: true,
          refusedBy: null,
        };
      })
    : [
        { id: "small", label: "Small", cpus: 0.5, memoryMb: 1024, pidsLimit: 256, available: true, refusedBy: null },
        { id: "medium", label: "Medium", cpus: 1, memoryMb: 2048, pidsLimit: 512, available: true, refusedBy: null },
        { id: "large", label: "Large", cpus: 2, memoryMb: 4096, pidsLimit: 1024, available: true, refusedBy: null },
        { id: "xl", label: "XL", cpus: 4, memoryMb: 8192, pidsLimit: 2048, available: true, refusedBy: null },
      ];

  const maxCpu = Math.max(Number(rawCaps.maxCpu ?? 8), ...sizes.map((s) => s.cpus));
  const maxMemMb = Math.max(
    Number(rawCaps.maxMemoryGb ?? 16) * 1024,
    ...sizes.map((s) => s.memoryMb),
  );

  return {
    ...rawCaps,
    images: imageIds.length ? imageIds : Object.keys(getTemplateCatalogMeta()),
    templates: templates.length
      ? templates
      : Object.entries(getTemplateCatalogMeta()).map(([image, meta]) => ({
          ...meta,
          image,
          description: meta.summary,
          available: true,
          refusedBy: null,
        })),
    defaultTemplate: templates[0]?.id || "python-3.12",
    defaultImage: imageIds[0] || "omega/python-3.12:latest",
    sizes,
    defaultSize: sizes.find((s) => s.id === "small")?.id || sizes[0]?.id || "small",
    customLimits: false,
    networkModes: ["none", "full"],
    defaultNetwork: "none",
    idleTtlSeconds: { min: 300, default: 1800, max: 86400 },
    limits: {
      min: { cpus: 0.5, memoryMb: 512, pidsLimit: 64 },
      default: { cpus: 0.5, memoryMb: 1024, pidsLimit: 256 },
      max: { cpus: maxCpu, memoryMb: maxMemMb, pidsLimit: 2048 },
    },
    maxActiveSandboxes: rawCaps.maxActiveSandboxes ?? 20,
    settings: rawCaps.settings ?? { canEdit: true },
  };
}

function normalizeSandboxListPayload(
  data,
  prototypeBuild = isPrototypeBuild(),
) {
  if (!data || typeof data !== "object") return data;
  // Never fabricate sizes, GPU templates, 20-sandbox caps, or editable settings
  // on non-prototype builds when a backend response omits EE's full caps shape.
  if (!prototypeBuild) return data;
  const normalizedCaps = normalizeSandboxCaps(data.caps, prototypeBuild);
  const rawList = Array.isArray(data.sandboxes) ? data.sandboxes : null;
  const sandboxes = rawList
    ? rawList.map((item) =>
        item && !item.state && item.status
          ? normalizeSandboxRecord(item, prototypeBuild)
          : item?.cpu && !item?.limits
            ? normalizeSandboxRecord(item, prototypeBuild)
            : item,
      )
    : data.sandboxes;
  return {
    ...data,
    ...(normalizedCaps !== data.caps ? { caps: normalizedCaps } : {}),
    ...(sandboxes !== data.sandboxes ? { sandboxes } : {}),
  };
}

const LEGACY_UNSUPPORTED_CREATE_FIELDS = new Set([
  "cpu",
  "memoryGb",
  "profile",
  "timeoutSeconds",
]);

function sanitizeCreateInput(input) {
  if (!input || typeof input !== "object" || Array.isArray(input)) return input;
  let dirty = false;
  for (const key of LEGACY_UNSUPPORTED_CREATE_FIELDS) {
    if (Object.prototype.hasOwnProperty.call(input, key)) {
      dirty = true;
      break;
    }
  }
  if (!dirty) return input;
  const cleaned = {};
  for (const [key, value] of Object.entries(input)) {
    if (!LEGACY_UNSUPPORTED_CREATE_FIELDS.has(key)) cleaned[key] = value;
  }
  return cleaned;
}

function stripNullGpu(input) {
  if (!input || typeof input !== "object" || Array.isArray(input)) return input;
  if (
    input.gpu === null ||
    input.gpu === undefined ||
    input.gpu === "" ||
    (typeof input.gpu === "string" && input.gpu.trim().toLowerCase() === "none")
  ) {
    const { gpu: _gpu, ...rest } = input;
    return rest;
  }
  return input;
}

function attachAuthProxyMeta(body) {
  const list = Array.isArray(body?.rules) ? [...body.rules] : [];
  if (body?.enforced === true) {
    Object.defineProperty(list, "enforced", {
      value: true,
      enumerable: false,
    });
  }
  return list;
}

  return {
    /** -> { sandboxes, caps, provider, facts } */
    list: ({ signal, metadata } = {}) =>
      (typeof metadata === "string" && metadata.trim()
        ? observe("list", sandboxRoutes.list(), {
            ...(signal ? { signal } : {}),
            query: { metadata: metadata.trim() },
          })
        : read("list", sandboxRoutes.list(), signal)
      ).then((payload) =>
        normalizeSandboxListPayload(payload, prototypeBuild),
      ),
    get: (id, { signal } = {}) =>
      read("record", sandboxRoutes.one(id), signal).then((body) =>
        normalizeSandboxRecord(body.sandbox || body, prototypeBuild),
      ),
    create: (input, { idempotencyKey } = {}) =>
      observe(
        "create",
        sandboxRoutes.list(),
        {
          ...postOptions(sanitizeCreateInput(input), idempotencyKey),
          onSend: onlyHere(),
        },
      ).then((body) =>
        normalizeSandboxRecord(body.sandbox || body, prototypeBuild),
      ),
    update: (id, input) =>
      omegaJson(sandboxRoutes.one(id), {
        method: "PATCH",
        json: stripNullGpu(input),
      }).then((body) =>
        normalizeSandboxRecord(body.sandbox || body, prototypeBuild),
      ),
    destroy: (id, request) =>
      omegaJson(sandboxRoutes.one(id), {
        method: "DELETE",
        ...request,
      }).then((body) =>
        normalizeSandboxRecord(body.sandbox || body, prototypeBuild),
      ),
    hibernate: (id) =>
      post(sandboxRoutes.lifecycle(id, "hibernate")).then((b) =>
        normalizeSandboxRecord(b.sandbox || b, prototypeBuild),
      ),
    pause: (id) =>
      post(sandboxRoutes.lifecycle(id, "pause")).then((b) =>
        normalizeSandboxRecord(b.sandbox || b, prototypeBuild),
      ),
    resume: (id) =>
      post(sandboxRoutes.lifecycle(id, "resume")).then((b) =>
        normalizeSandboxRecord(b.sandbox || b, prototypeBuild),
      ),
    fork: (id, input = {}, { idempotencyKey } = {}) =>
      post(sandboxRoutes.fork(id), input, idempotencyKey).then(
        (b) => b.sandbox,
      ),
    metrics: (id, { signal } = {}) =>
      omegaJson(sandboxRoutes.metrics(id), signal ? { signal } : {}).then(
        (b) => b.metrics,
      ),
    channelToken: (id) =>
      post(sandboxRoutes.channelToken(id), {}).then((b) => b.channel),
    services: (id, { signal } = {}) =>
      omegaJson(sandboxRoutes.services(id), signal ? { signal } : {}).then(
        (b) => b.services ?? [],
      ),
    startService: (id, input) =>
      post(sandboxRoutes.services(id), input).then((b) => b.service),
    stopService: (id, serviceId) =>
      post(sandboxRoutes.serviceStop(id, serviceId)).then((b) => b.service),
    serviceLogs: (id, serviceId) =>
      omegaJson(sandboxRoutes.serviceLogs(id, serviceId)),
    mintPreviewToken: (id, serviceId) =>
      post(sandboxRoutes.servicePreviewToken(id, serviceId)),
    resize: (id, input, { allowGpuDetach = false } = {}) =>
      post(
        sandboxRoutes.resize(id),
        allowGpuDetach ? input : stripNullGpu(input),
      ),
    listImages: ({ signal } = {}) =>
      omegaJson(sandboxRoutes.images(), signal ? { signal } : {}).then(
        (b) => b?.images ?? [],
      ),
    buildImage: (input) => post(sandboxRoutes.imageBuild(), input),
    setImageWarmPool: (imageId, target) =>
      post(sandboxRoutes.imageWarm(imageId), { target }),
    getAuthProxy: (id, { signal } = {}) =>
      omegaJson(sandboxRoutes.authProxy(id), signal ? { signal } : {}).then(
        attachAuthProxyMeta,
      ),
    updateAuthProxy: (id, rules) =>
      omegaJson(sandboxRoutes.authProxy(id), {
        method: "PUT",
        json: { rules },
      }).then(attachAuthProxyMeta),
    /**
     * Run Python code in the sandbox code interpreter (`POST /workspace/sandboxes/:id/code`).
     * EE streams Server-Sent Events (`started`, `stdout`, `stderr`, `result`, `error`, `end`)
     * on success and returns a JSON refusal before opening the stream when unavailable.
     * `onEvent(name, payload)` hears each event as it comes; the answer holds them all.
     */
    runCode: (id, input, { signal, onEvent, onAlive } = {}) =>
      new Promise((resolve, reject) => {
        let stdout = "";
        let stderr = "";
        const results = [];
        let error = null;
        let endInfo = null;
        let startedInfo = null;
        const handle = openOmegaStream(sandboxRoutes.code(id), {
          method: "POST",
          json: input,
          resumable: false,
          signal,
          onAlive,
          ...(omegaFetch !== sharedOmegaFetch ? { omegaFetch } : {}),
          onEvent: (event) => {
            const payload =
              event?.json && typeof event.json === "object"
                ? event.json
                : event?.data && typeof event.data === "object"
                  ? event.data
                  : {};
            onEvent?.(event?.event, payload);
            if (event?.event === "started") {
              startedInfo = payload;
            } else if (event?.event === "stdout") {
              const text = payload.data ?? payload.chunk ?? "";
              if (typeof text === "string") stdout += text;
            } else if (event?.event === "stderr") {
              const text = payload.data ?? payload.chunk ?? "";
              if (typeof text === "string") stderr += text;
            } else if (event?.event === "result") {
              results.push(payload);
            } else if (event?.event === "error") {
              error = payload;
            } else if (event?.event === "end" || event?.event === "exit") {
              endInfo = payload;
            }
          },
        });
        Promise.resolve(handle?.done)
          .then((doneResult) => {
            // Once the sandbox has said how it ended, a connection that breaks
            // after that changes nothing.
            if (doneResult?.ok === false && endInfo === null) {
              reject(new OmegaError(doneResult));
              return;
            }
            // A stream that closes without an `end` frame (proxy cut, daemon
            // restart, network drop) never reported an exit status. Surface it
            // as incomplete instead of inventing a successful `exit 0`.
            const incomplete = endInfo === null;
            const failure =
              typeof endInfo?.failure === "string"
                ? endInfo.failure
                : incomplete
                  ? INCOMPLETE_RUN_MESSAGE
                  : undefined;
            const timedOut = Boolean(endInfo?.timedOut);
            const cancelled = Boolean(endInfo?.cancelled);
            const interrupted = Boolean(endInfo?.interrupted);
            const truncated = Boolean(endInfo?.truncated);
            const exitCode =
              typeof endInfo?.exitCode === "number"
                ? endInfo.exitCode
                : incomplete
                  ? null
                  : error || failure || timedOut || cancelled || interrupted
                    ? 1
                    : 0;
            resolve({
              stdout,
              stderr,
              results,
              error,
              exitCode,
              incomplete,
              durationMs:
                typeof endInfo?.durationMs === "number"
                  ? endInfo.durationMs
                  : undefined,
              executionCount:
                typeof endInfo?.executionCount === "number"
                  ? endInfo.executionCount
                  : typeof startedInfo?.executionCount === "number"
                    ? startedInfo.executionCount
                    : null,
              timedOut,
              cancelled,
              interrupted,
              truncated,
              ...(failure !== undefined ? { failure } : {}),
              ...(startedInfo?.execId ? { execId: startedInfo.execId } : {}),
              ...(startedInfo?.contextId
                ? { contextId: startedInfo.contextId }
                : {}),
            });
          })
          .catch(reject);
      }),
    /** Stop the sandbox's kept Python and start it anew: its variables are cleared. */
    restartCode: (id) => post(sandboxRoutes.codeRestart(id), {}),
    networkPolicy: (id, { signal } = {}) =>
      omegaJson(sandboxRoutes.networkPolicy(id), signal ? { signal } : {}).then(
        (b) => b.policy,
      ),
    updateNetworkPolicy: (id, policy, revision) =>
      omegaJson(sandboxRoutes.networkPolicy(id), {
        method: "PUT",
        json: policy,
        headers: { "If-Match": `"${revision}"` },
      }).then((b) => b.policy),
    deleteSnapshot: (id, snapshotId) =>
      omegaJson(sandboxRoutes.snapshotOne(id, snapshotId), {
        method: "DELETE",
      }),
    /** -> { path, entries: [{ name, size, mode, directory? }] } */
    listFiles: (id, path = "") =>
      omegaJson(sandboxRoutes.files(id), { query: path ? { path } : {} }).then(
        (body) => {
          if (Array.isArray(body?.entries)) return body;
          const files = Array.isArray(body?.files) ? body.files : [];
          return {
            ...body,
            path: body?.path ?? path ?? "",
            entries: files.map((f) => ({
              name: f.name || f.path,
              path: f.path || f.name,
              size: f.size ?? (f.content ? f.content.length : 0),
              directory: f.type === "directory" || Boolean(f.directory),
              content: f.content,
            })),
            files,
          };
        },
      ),
    /**
     * Subscribe to live confined workspace file-change events
     * (`GET /workspace/sandboxes/:id/files/watch?path=...`).
     * Emits structured `heartbeat`, `change` (`create`/`modify`/`delete`/`rename`),
     * and `closed` frames over Server-Sent Events.
     */
    watchFiles: (
      id,
      { path = "", recursive = true, signal, onEvent, onOpen, onState } = {},
    ) => {
      const query = {};
      if (typeof path === "string" && path.length > 0) query.path = path;
      if (recursive === false) query.recursive = "false";
      return openOmegaStream(sandboxRoutes.filesWatch(id), {
        method: "GET",
        query,
        resumable: false,
        signal,
        ...(omegaFetch !== sharedOmegaFetch ? { omegaFetch } : {}),
        onOpen,
        onState,
        onEvent: (frame) => {
          const payload =
            frame?.json && typeof frame.json === "object"
              ? frame.json
              : frame?.data && typeof frame.data === "object"
                ? frame.data
                : {};
          onEvent?.({
            event: frame?.event || "message",
            id: frame?.id ?? null,
            data: payload,
            ...payload,
          });
        },
      });
    },
    /** -> { path, encoding, content, bytes, truncated, modifiedAt, version? } */
    readFile: (id, relPath) =>
      omegaJson(sandboxRoutes.file(id, relPath)).then((body) => body.file || body),
    /**
     * `over` is the file as it was read right before, or null when there was
     * none: the write then replaces only that one, and is refused with
     * `file_changed` when somebody else was faster. A file without a `version`
     * (an older server, or only a part of the file) is replaced as it is.
     */
    writeFile: (id, relPath, content, over) =>
      omegaJson(sandboxRoutes.file(id, relPath), {
        method: "PUT",
        json: { content, encoding: "utf8" },
        headers: onlyOver(over),
      }).then((body) => body.file || body),
    /**
     * -> Blob: one file's bytes, streamed from inside the sandbox (EE types
     * it by extension only and always as an attachment).
     */
    downloadFile: async (id, relPath, { signal } = {}) => {
      const result = await omegaFetch(sandboxRoutes.download(id, relPath), {
        raw: true,
        headers: { Accept: "*/*" },
        signal,
      });
      if (!result.ok) throw new OmegaError(result);
      return result.response.blob();
    },
    /** -> { path, bytes, modifiedAt }: the file's bytes as the request body. */
    uploadFile: (id, relPath, file) =>
      omegaJson(sandboxRoutes.upload(id, relPath), {
        method: "PUT",
        body: file,
        headers: {
          "Content-Type": "application/octet-stream",
          "Idempotency-Key": uploadKey(),
        },
      }).then((body) => body.file),
    /** A file or link; a folder only when empty unless `recursive`. */
    deletePath: (id, relPath, { recursive = false } = {}) =>
      omegaJson(sandboxRoutes.file(id, relPath), {
        method: "DELETE",
        query: recursive ? { recursive: "true" } : {},
      }).then((body) => body.deleted),
    /** Rename within the workspace; `to` must not exist. */
    movePath: (id, from, to) =>
      omegaJson(sandboxRoutes.move(id), {
        method: "POST",
        json: { from, to },
      }).then((body) => body.moved),
    makeFolder: (id, relPath) =>
      omegaJson(sandboxRoutes.folder(id, relPath), { method: "PUT" }).then(
        (body) => body.folder,
      ),
    snapshots: (id) =>
      omegaJson(sandboxRoutes.snapshots(id)).then((body) =>
        requireList(body, "snapshots"),
      ),
    snapshot: (id, { idempotencyKey } = {}) =>
      post(sandboxRoutes.snapshots(id), undefined, idempotencyKey).then(
        (body) => body.snapshot,
      ),
    restore: (id, snapshotId, input, { idempotencyKey } = {}) =>
      post(sandboxRoutes.restore(id, snapshotId), input, idempotencyKey).then(
        (body) => body.sandbox,
      ),
    activity: (id) =>
      omegaJson(sandboxRoutes.activity(id)).then((body) => body.activity),
    /**
     * -> { settings, operator, canEdit, caps, updatedAt?, updatedBy? }: this
     * workspace's sandbox settings and the operator's layer they narrow.
     */
    settings: ({ signal } = {}) =>
      read("settings", sandboxRoutes.settings(), signal),
    /** Owners and admins only; EE answers 403 role_forbidden otherwise. */
    saveSettings: (input) =>
      omegaJson(sandboxRoutes.settings(), {
        method: "PUT",
        json: input,
        onSend: onlyHere(),
      }),
    /**
     * Container templates come from the workspace's environment profiles.
     * This workspace has none to start from, which is not an error to show,
     * when the gateway or EE answers 404 with either code:
     * - not_found: environments are hidden from the hosted Console until they
     *   can be made there (the route manifest's `hidden` list);
     * - product_not_admitted: the route belongs to Console, and this
     *   workspace is admitted to Sandboxes only.
     * Any other failure is still thrown.
     */
    environments: () =>
      omegaJson("/workspace/environments").then(
        (body) => body?.environments ?? [],
        (error) => {
          if (error?.status === 404 && NO_ENVIRONMENTS.has(error?.code))
            return [];
          throw error;
        },
      ),
    cancelExec: (id, execId) => post(sandboxRoutes.cancel(id, execId)),
    /**
     * Run one command as an SSE stream. Never resumable: re-sending the POST
     * would run the command a second time. With `keep`, for a server that has
     * backgroundCommands, it goes on when the page is closed (keptCommands.js).
     */
    exec: (id, input, { keep = false, ...options } = {}) => {
      const stream = ({ onEvent, onState, onAlive, signal }) =>
        openStream(sandboxRoutes.exec(id), {
          method: "POST",
          json: input,
          resumable: false,
          onEvent,
          onState,
          onAlive,
          signal,
        });
      if (!keep) return stream(options);
      return runKept(
        {
          start: () => post(sandboxRoutes.exec(id), { ...input, detached: true }),
          read: (execId, more) =>
            readCommand(openStream, sandboxRoutes.commandOutput(id, execId), more),
          stream,
        },
        options,
      );
    },
    /** Read a command that the sandbox keeps, from its start. */
    readCommand: (id, execId, options) =>
      readCommand(openStream, sandboxRoutes.commandOutput(id, execId), options),
    /**
     * The commands that the sandbox keeps, for a day after their end: running
     * ones first, then the newest. Only for a server with backgroundCommands.
     */
    listCommands: (id) =>
      omegaJson(sandboxRoutes.commands(id)).then((body) =>
        Array.isArray(body?.processes) ? body.processes : [],
      ),
  };
}
