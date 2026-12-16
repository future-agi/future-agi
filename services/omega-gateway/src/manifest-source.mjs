// Where the Console route manifest comes from: the EE daemon this gateway fronts, at runtime.
//
// EE serves its route manifest at GET /host/console-route-manifest on the same base URL the
// gateway forwards Console traffic to (OMEGA_REMOTE_BASE_URL). The request is signed with the
// scheme and secret of EE's host events: HMAC-SHA256 over "<t>.GET /host/console-route-manifest"
// with one key of the JSON file named by OMEGA_HOST_EVENTS_SECRETS_FILE (EE reads the same
// setting), sent as `x-omega-host-signature: t=<unix seconds>,kid=<key id>,v1=<lowercase hex>`.
// EE answers {"schemaVersion":"console-route-manifest/v1","sha256":"<hex>","manifest":{...}}
// with ETag "<sha256>"; the gateway checks the sha256 over the manifest's raw bytes as received
// (between the `"manifest":` prefix and the body's final closing brace, never a re-serialisation),
// compiles it with the same strict compiler as before (manifest.mjs) and asks again every refresh
// interval with If-None-Match carrying the exact ETag it holds, so a 304 keeps what is loaded.
// Only GET is ever sent.
//
// Fail closed, always: until a verified manifest is loaded, and immediately on any authoritative
// refusal or integrity/config error (no secrets file or a bad one, no route policy, 404 because
// EE has no host-event secrets, 401 for the signature, a sha256 or ETag mismatch, a manifest the
// compiler or route policy refuses), `current()` is the empty manifest: every Console route is
// refused 403 route_not_in_manifest.
//
// Transient transport/availability faults (network error, timeout, 502/503/504 during EE restart
// or load spike) NEVER open an unloaded gateway, but when a verified manifest is already loaded
// they retain it in a bounded `stale` grace window (`maxStaleMs`, default 5 minutes) while
// retrying with exponential backoff, failing closed once the window expires. On an unexpected
// `route_not_in_manifest` miss (for example after an EE restart deployed a new manifest or after
// EE recovered from downtime), a cooldown-gated coalesced `refreshOnMiss()` reloads immediately
// without manual gateway restart.
// Each attempt logs one `omega-gateway.route-manifest` line with its status and reason. No log
// line, error or answer carries the secret, the signature or the secrets file's contents.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import {
  compileConsoleRouteManifest,
  CONSOLE_ROUTE_MANIFEST_SCHEMA,
  EMPTY_ROUTE_MANIFEST,
} from "./manifest.mjs";
import { checkPolicyAgainstManifest } from "./route-policy.mjs";

/** EE's endpoint (the contract), on the forward target's base URL. */
export const MANIFEST_ENDPOINT = "/host/console-route-manifest";
export const SIGNATURE_HEADER = "x-omega-host-signature";
export const SECRETS_SCHEMA = "omega-host-events-secrets/v1";
/** The same setting name EE reads its host-event secrets from. */
export const SECRETS_SETTING = "OMEGA_HOST_EVENTS_SECRETS_FILE";
export const KEY_ID_SETTING = "OMEGA_GATEWAY_HOST_EVENTS_KEY_ID";
export const MANIFEST_EVENT = "omega-gateway.route-manifest";
export const NOT_CONFIGURED = "EE manifest endpoint not configured";
const KEY_ID = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const MIN_SECRET_BYTES = 32;
const MAX_KEYS = 8;
const MAX_MANIFEST_BYTES = 4 * 1024 * 1024;
const REFUSAL_CODES = new Set([
  "signature_missing",
  "signature_invalid",
  "signature_expired",
]);

const TRANSIENT_HTTP_STATUSES = new Set([502, 503, 504]);
const DEFAULT_MAX_STALE_MS = 300_000;
const DEFAULT_MISS_REFRESH_COOLDOWN_MS = 2_000;
const DEFAULT_RETRY_BASE_MS = 1_000;

/** An attempt that fails closed (or enters bounded stale grace when `transient` is true); never holds a secret. */
class ManifestRefused extends Error {
  constructor(reason, { transient = false, localConfig = false } = {}) {
    super(reason);
    this.transient = transient;
    this.localConfig = localConfig;
  }
}
const refuse = (reason, options) => {
  throw new ManifestRefused(reason, options);
};

/**
 * The signing key from the host-event secrets file: the first key, or the one `keyId` names.
 * Refuses a relative path, a file group or other may read or write, a bad shape and a short key.
 */
export function readSigningKey(file, keyId = "") {
  const local = { localConfig: true };
  if (!file) refuse(`${SECRETS_SETTING} is not set`, local);
  if (!path.isAbsolute(file))
    refuse(`${SECRETS_SETTING} must be an absolute path`, local);
  let stat;
  try {
    stat = fs.statSync(file);
  } catch {
    refuse(`${SECRETS_SETTING} names a file that cannot be read`, local);
  }
  if (!stat.isFile())
    refuse(`${SECRETS_SETTING} does not name a regular file`, local);
  if ((stat.mode & 0o077) !== 0)
    refuse(
      `${SECRETS_SETTING} names a file that group or other may access (mode must be 0600 or 0400)`,
      local,
    );
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    refuse(`${SECRETS_SETTING} names a file that is not JSON`, local);
  }
  const badShape = () =>
    refuse(`${SECRETS_SETTING} names a file with a bad shape`, local);
  if (
    parsed === null ||
    typeof parsed !== "object" ||
    Array.isArray(parsed) ||
    Object.keys(parsed).sort().join(",") !== "keys,schemaVersion" ||
    parsed.schemaVersion !== SECRETS_SCHEMA ||
    !Array.isArray(parsed.keys) ||
    parsed.keys.length < 1 ||
    parsed.keys.length > MAX_KEYS
  )
    badShape();
  const seen = new Set();
  for (const entry of parsed.keys) {
    if (
      entry === null ||
      typeof entry !== "object" ||
      Array.isArray(entry) ||
      Object.keys(entry).sort().join(",") !== "keyId,secret" ||
      typeof entry.keyId !== "string" ||
      !KEY_ID.test(entry.keyId) ||
      seen.has(entry.keyId) ||
      typeof entry.secret !== "string"
    )
      badShape();
    seen.add(entry.keyId);
    if (Buffer.byteLength(entry.secret, "utf8") < MIN_SECRET_BYTES)
      refuse(
        `${SECRETS_SETTING} names a file with a secret shorter than ${MIN_SECRET_BYTES} bytes`,
        local,
      );
  }
  const chosen = keyId
    ? parsed.keys.find((entry) => entry.keyId === keyId)
    : parsed.keys[0];
  if (chosen === undefined)
    refuse(
      `${KEY_ID_SETTING} names no key in the ${SECRETS_SETTING} file`,
      local,
    );
  return Object.freeze({
    keyId: chosen.keyId,
    key: Buffer.from(chosen.secret, "utf8"),
  });
}

/** The `x-omega-host-signature` value for one GET of the manifest endpoint at `now` (ms). */
export function signManifestRequest({ keyId, key }, now = Date.now()) {
  const t = Math.floor(now / 1000);
  const v1 = crypto
    .createHmac("sha256", key)
    .update(`${t}.GET ${MANIFEST_ENDPOINT}`)
    .digest("hex");
  return `t=${t},kid=${keyId},v1=${v1}`;
}

/**
 * The raw bytes of the top-level `manifest` value as received: everything between the
 * `"manifest":` prefix and the final closing brace of the body (EE's contract, so a hand-formatted
 * manifest keeps its own spacing and trailing newline). The value must be the body's last member;
 * undefined when it is absent, given twice or followed by another member. The body is scanned as
 * latin1, one character per byte: JSON's structural characters are ASCII and no byte of a
 * multi-byte UTF-8 character can be mistaken for one, so the indexes are byte offsets.
 */
export function rawManifestBytes(body) {
  const text = body.toString("latin1");
  let i = 0;
  const skipSpace = () => {
    while (i < text.length && " \t\r\n".includes(text[i])) i += 1;
  };
  const readString = () => {
    const start = i;
    i += 1;
    while (i < text.length) {
      if (text[i] === "\\") i += 2;
      else if (text[i] === '"') return text.slice(start, (i += 1));
      else i += 1;
    }
    return undefined;
  };
  const skipValue = () => {
    skipSpace();
    if (text[i] === '"') return readString();
    if (text[i] === "{" || text[i] === "[") {
      let depth = 0;
      while (i < text.length) {
        const c = text[i];
        if (c === '"') {
          readString();
          continue;
        }
        if (c === "{" || c === "[") depth += 1;
        else if (c === "}" || c === "]") {
          depth -= 1;
          if (depth === 0) {
            i += 1;
            return;
          }
        }
        i += 1;
      }
      return;
    }
    while (i < text.length && !",}] \t\r\n".includes(text[i])) i += 1;
  };
  const closing = text.trimEnd().length - 1;
  skipSpace();
  if (text[i] !== "{" || text[closing] !== "}") return undefined;
  i += 1;
  let found;
  for (;;) {
    skipSpace();
    if (text[i] !== '"') break;
    const key = readString();
    skipSpace();
    if (text[i] !== ":") return undefined;
    i += 1;
    const from = i;
    skipValue();
    skipSpace();
    if (key === '"manifest"') {
      // The value runs to the body's final closing brace: it must be the last member.
      if (found !== undefined || i !== closing) return undefined;
      found = body.subarray(from, closing);
    }
    if (text[i] === ",") i += 1;
    else break;
  }
  return found;
}

const sha256 = (value) =>
  crypto.createHash("sha256").update(value).digest("hex");

/**
 * Check one 200 answer (its raw bytes) and return the parsed manifest JSON, its sha256 and the
 * ETag to send back. The declared sha256 must be the sha256 of the manifest's raw bytes as
 * received, never of a re-serialisation; an ETag, when present, must name the same sha256
 * (exact or weak) and is kept exactly as received.
 */
export function checkManifestAnswer(body, etag) {
  let envelope;
  try {
    envelope = JSON.parse(body.toString("utf8"));
  } catch {
    refuse("EE manifest answer is not JSON");
  }
  if (
    envelope === null ||
    typeof envelope !== "object" ||
    Array.isArray(envelope) ||
    Object.keys(envelope).sort().join(",") !== "manifest,schemaVersion,sha256"
  )
    refuse("EE manifest answer has missing or unknown fields");
  if (envelope.schemaVersion !== CONSOLE_ROUTE_MANIFEST_SCHEMA)
    refuse("EE manifest answer has an unsupported schemaVersion");
  if (typeof envelope.sha256 !== "string" || !SHA256.test(envelope.sha256))
    refuse("EE manifest answer has no valid sha256");
  if (
    etag !== null &&
    etag !== undefined &&
    etag !== `"${envelope.sha256}"` &&
    etag !== `W/"${envelope.sha256}"`
  )
    refuse("EE manifest ETag does not name the declared sha256");
  const raw = rawManifestBytes(body);
  if (raw === undefined)
    refuse("EE manifest answer does not end with the manifest value");
  if (sha256(raw) !== envelope.sha256)
    refuse("EE manifest bytes do not match the declared sha256");
  return {
    manifest: envelope.manifest,
    sha256: envelope.sha256,
    etag: etag ?? `"${envelope.sha256}"`,
  };
}

const closedState = (reason, { transient = false, retryAfterSec = 5 } = {}) =>
  Object.freeze({
    status: "closed",
    reason,
    transient,
    retryAfterSec: transient ? retryAfterSec : null,
    manifest: EMPTY_ROUTE_MANIFEST,
    sha256: null,
    etag: null,
  });

/** A fixed manifest (tests and callers that compiled their own); never fetched or refreshed. */
export function staticManifestSource(manifest) {
  return Object.freeze({
    current: () => manifest,
    state: () => ({ status: "static", manifest }),
    ready: Promise.resolve(),
    refresh: async () => {},
    refreshOnMiss: () => false,
    start() {},
    stop() {},
  });
}

/**
 * The runtime source. `current()` is the compiled manifest last loaded, kept inside a bounded
 * `stale` grace window on transient transport/availability faults (never on an authoritative
 * refusal, integrity error, or when no manifest has loaded yet), and the empty manifest whenever
 * closed. `ready` settles after the first attempt.
 *
 * @param {{ baseUrl: string, secretsFile?: string, keyId?: string, refreshMs?: number,
 *           timeoutMs?: number, maxStaleMs?: number, missRefreshCooldownMs?: number,
 *           retryBaseMs?: number, policy: object | null, policyReason?: string,
 *           fetchImpl?: typeof fetch, log?: (record: object) => void, now?: () => number }} options
 */
export function createManifestSource({
  baseUrl,
  secretsFile = "",
  keyId = "",
  refreshMs = 30_000,
  timeoutMs = 12_000,
  maxStaleMs = DEFAULT_MAX_STALE_MS,
  missRefreshCooldownMs = DEFAULT_MISS_REFRESH_COOLDOWN_MS,
  retryBaseMs = DEFAULT_RETRY_BASE_MS,
  policy,
  policyReason = "no route policy",
  fetchImpl = globalThis.fetch,
  log = () => {},
  now = Date.now,
}) {
  let state = closedState("not loaded yet");
  let inFlight = null;
  let timer = null;
  let started = false;
  let consecutiveTransientFailures = 0;
  let lastAttemptAt = -Infinity;
  let lastFailureLocalConfig = false;

  const record = (next, extra = {}) => {
    state = next;
    try {
      log({
        event: MANIFEST_EVENT,
        status: next.status,
        ...(next.reason ? { reason: next.reason } : {}),
        ...(next.sha256 ? { sha256: next.sha256 } : {}),
        ...(next.status === "closed"
          ? {}
          : { routes: next.manifest.routes.length }),
        ...extra,
      });
    } catch {}
  };

  const scheduleNext = () => {
    if (!started) return;
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    const delay =
      consecutiveTransientFailures > 0
        ? Math.min(
            refreshMs,
            Math.max(
              10,
              Math.min(retryBaseMs, refreshMs) *
                2 ** Math.min(consecutiveTransientFailures - 1, 10),
            ),
          )
        : refreshMs;
    timer = setTimeout(() => {
      timer = null;
      refresh();
    }, delay);
    timer.unref?.();
  };

  async function attempt() {
    if (policy === null || policy === undefined)
      refuse(policyReason, { localConfig: true });
    const signer = readSigningKey(secretsFile, keyId);
    // The ETag EE gave with the loaded manifest, sent back exactly; none after a close.
    const held = state.status === "closed" ? null : state.etag;
    let response;
    try {
      response = await fetchImpl(`${baseUrl}${MANIFEST_ENDPOINT}`, {
        method: "GET",
        redirect: "manual",
        signal: AbortSignal.timeout(timeoutMs),
        headers: {
          accept: "application/json",
          [SIGNATURE_HEADER]: signManifestRequest(signer, now()),
          ...(held ? { "if-none-match": held } : {}),
        },
      });
    } catch (error) {
      refuse(
        `EE manifest endpoint unreachable (${error?.cause?.code ?? error?.name ?? "error"})`,
        { transient: true },
      );
    }
    const status = response.status;
    if (status === 304) {
      await response.body?.cancel().catch(() => {});
      if (held === null) refuse("EE answered 304 with no manifest loaded");
      return {
        status: "unchanged",
        manifest: state.manifest,
        sha256: state.sha256,
        etag: state.etag,
        reason: undefined,
      };
    }
    if (status === 404) {
      await response.body?.cancel().catch(() => {});
      refuse(NOT_CONFIGURED);
    }
    if (TRANSIENT_HTTP_STATUSES.has(status)) {
      await response.body?.cancel().catch(() => {});
      refuse(`EE manifest endpoint answered ${status}`, { transient: true });
    }
    const length = Number(response.headers.get("content-length") ?? 0);
    if (length > MAX_MANIFEST_BYTES) {
      await response.body?.cancel().catch(() => {});
      refuse("EE manifest answer is too large");
    }
    let bytes;
    try {
      bytes = Buffer.from(await response.arrayBuffer());
      if (bytes.length > MAX_MANIFEST_BYTES)
        refuse("EE manifest answer is too large");
    } catch (error) {
      if (error instanceof ManifestRefused) throw error;
      refuse(
        `EE manifest endpoint unreachable (${error?.cause?.code ?? error?.name ?? "error"})`,
        { transient: true },
      );
    }
    if (status === 401) {
      let code = "unknown";
      try {
        const error = JSON.parse(bytes.toString("utf8"))?.error;
        if (REFUSAL_CODES.has(error)) code = error;
      } catch {}
      refuse(`EE refused the manifest request signature (${code})`);
    }
    if (status !== 200) refuse(`EE manifest endpoint answered ${status}`);
    const checked = checkManifestAnswer(bytes, response.headers.get("etag"));
    let manifest;
    try {
      manifest = compileConsoleRouteManifest(checked.manifest, {
        triggerSignatureRoutes: policy.triggerSignature,
      });
    } catch (error) {
      refuse(`EE manifest refused by the compiler: ${error.message}`);
    }
    let fit;
    try {
      fit = checkPolicyAgainstManifest(policy, manifest);
    } catch (error) {
      refuse(`route policy does not fit EE's manifest: ${error.message}`);
    }
    return {
      status: "loaded",
      manifest,
      sha256: checked.sha256,
      etag: checked.etag,
      policyUnmatched: fit.unmatched,
    };
  }

  /** One attempt; concurrent callers share it. */
  function refresh() {
    if (inFlight) return inFlight;
    inFlight = attempt()
      .then(
        ({ policyUnmatched, ...next }) => {
          consecutiveTransientFailures = 0;
          lastFailureLocalConfig = false;
          lastAttemptAt = now();
          record(
            Object.freeze(next),
            policyUnmatched ? { policyUnmatched } : {},
          );
        },
        (error) => {
          const at = now();
          lastAttemptAt = at;
          const isTransient = error instanceof ManifestRefused && error.transient;
          lastFailureLocalConfig =
            error instanceof ManifestRefused && error.localConfig;
          const reason =
            error instanceof ManifestRefused
              ? error.message
              : "EE manifest load failed";
          if (isTransient) {
            consecutiveTransientFailures += 1;
            if (state.status !== "closed" && maxStaleMs > 0) {
              const staleSince =
                state.status === "stale" ? state.staleSince : at;
              const staleMs = Math.max(0, at - staleSince);
              if (staleMs < maxStaleMs) {
                record(
                  Object.freeze({
                    status: "stale",
                    reason,
                    manifest: state.manifest,
                    sha256: state.sha256,
                    etag: state.etag,
                    staleSince,
                  }),
                  { staleMs },
                );
                return;
              }
              record(
                closedState(`${reason} (stale grace window exceeded)`, {
                  transient: true,
                }),
              );
              return;
            }
            record(closedState(reason, { transient: true }));
            return;
          } else {
            consecutiveTransientFailures = 0;
          }
          record(closedState(reason, { transient: false }));
        },
      )
      .finally(() => {
        inFlight = null;
        scheduleNext();
      });
    return inFlight;
  }

  /**
   * Cooldown-gated, coalesced fallback refresh on an unexpected `route_not_in_manifest` miss
   * (for example after an EE restart deployed new routes or after EE came back from downtime).
   * Never weakens fail-closed invariants: only a newly signed, sha256-verified manifest can open
   * or update the route table. Returns true iff the active manifest changed.
   */
  function refreshOnMiss() {
    const before = state.manifest;
    if (inFlight) {
      return inFlight.then(() => state.manifest !== before);
    }
    if (lastFailureLocalConfig) return false;
    if (now() - lastAttemptAt < missRefreshCooldownMs) return false;
    return refresh().then(() => state.manifest !== before);
  }

  const source = {
    current: () => state.manifest,
    state: () => state,
    refresh,
    refreshOnMiss,
    ready: null,
    /** The first attempt now, then periodic refresh with exponential backoff on transient failures. */
    start() {
      if (started) return source.ready;
      started = true;
      source.ready = refresh();
      return source.ready;
    },
    stop() {
      started = false;
      if (timer !== null) clearTimeout(timer);
      timer = null;
    },
  };
  return source;
}
