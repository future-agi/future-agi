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
// Fail closed, always: until a manifest is loaded, and from the moment any attempt fails (no
// secrets file or a bad one, no route policy, EE unreachable, 404 because EE has no host-event
// secrets, 401 for the signature, a sha256 or ETag mismatch, a manifest the compiler refuses),
// `current()` is the empty manifest: every Console route is refused 403 route_not_in_manifest.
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

/** An attempt that fails closed; its message is the logged reason and never holds a secret. */
class ManifestRefused extends Error {}
const refuse = (reason) => {
  throw new ManifestRefused(reason);
};

/**
 * The signing key from the host-event secrets file: the first key, or the one `keyId` names.
 * Refuses a relative path, a file group or other may read or write, a bad shape and a short key.
 */
export function readSigningKey(file, keyId = "") {
  if (!file) refuse(`${SECRETS_SETTING} is not set`);
  if (!path.isAbsolute(file))
    refuse(`${SECRETS_SETTING} must be an absolute path`);
  let stat;
  try {
    stat = fs.statSync(file);
  } catch {
    refuse(`${SECRETS_SETTING} names a file that cannot be read`);
  }
  if (!stat.isFile()) refuse(`${SECRETS_SETTING} does not name a regular file`);
  if ((stat.mode & 0o077) !== 0)
    refuse(
      `${SECRETS_SETTING} names a file that group or other may access (mode must be 0600 or 0400)`,
    );
  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    refuse(`${SECRETS_SETTING} names a file that is not JSON`);
  }
  const badShape = () =>
    refuse(`${SECRETS_SETTING} names a file with a bad shape`);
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
      );
  }
  const chosen = keyId
    ? parsed.keys.find((entry) => entry.keyId === keyId)
    : parsed.keys[0];
  if (chosen === undefined)
    refuse(`${KEY_ID_SETTING} names no key in the ${SECRETS_SETTING} file`);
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

const closedState = (reason) =>
  Object.freeze({
    status: "closed",
    reason,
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
    start() {},
    stop() {},
  });
}

/**
 * The runtime source. `current()` is the compiled manifest last loaded, or the empty manifest
 * whenever the last attempt failed. `ready` settles after the first attempt.
 *
 * @param {{ baseUrl: string, secretsFile?: string, keyId?: string, refreshMs?: number,
 *           timeoutMs?: number, policy: object | null, policyReason?: string,
 *           fetchImpl?: typeof fetch, log?: (record: object) => void, now?: () => number }} options
 */
export function createManifestSource({
  baseUrl,
  secretsFile = "",
  keyId = "",
  refreshMs = 30_000,
  timeoutMs = 5_000,
  policy,
  policyReason = "no route policy",
  fetchImpl = globalThis.fetch,
  log = () => {},
  now = Date.now,
}) {
  let state = closedState("not loaded yet");
  let inFlight = null;
  let timer = null;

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

  async function attempt() {
    if (policy === null || policy === undefined) refuse(policyReason);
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
      );
    }
    const status = response.status;
    if (status === 304) {
      await response.body?.cancel().catch(() => {});
      if (held === null) refuse("EE answered 304 with no manifest loaded");
      return { ...state, status: "unchanged", reason: undefined };
    }
    if (status === 404) {
      await response.body?.cancel().catch(() => {});
      refuse(NOT_CONFIGURED);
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
        ({ policyUnmatched, ...next }) =>
          record(
            Object.freeze(next),
            policyUnmatched ? { policyUnmatched } : {},
          ),
        (error) =>
          record(
            closedState(
              error instanceof ManifestRefused
                ? error.message
                : "EE manifest load failed",
            ),
          ),
      )
      .finally(() => {
        inFlight = null;
      });
    return inFlight;
  }

  const source = {
    current: () => state.manifest,
    state: () => state,
    refresh,
    ready: null,
    /** The first attempt now, then one every `refreshMs` (the timer never holds the process open). */
    start() {
      if (timer !== null) return source.ready;
      source.ready = refresh();
      timer = setInterval(() => {
        refresh();
      }, refreshMs);
      timer.unref?.();
      return source.ready;
    },
    stop() {
      if (timer !== null) clearInterval(timer);
      timer = null;
    },
  };
  return source;
}
