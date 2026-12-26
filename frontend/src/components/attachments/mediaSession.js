import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { registerUserStoreReset } from "src/utils/auth/userStoreResets";
import { mediaSessionHandleSchema, timestampSchema } from "./contract";

/**
 * Media-session handles for attachment playback (F01, traceAI #675).
 *
 * An exchange replies 204 with a non-secret session UUID and that session's
 * fixed expiry. The credential is only ever an HttpOnly cookie scoped to
 * /tracer/v1/attachment-media/{session}/, so sessions cannot overwrite one
 * another's cookies and a later exchange cannot orphan an earlier grant.
 *
 * Each resolve captures the tab's bearer and organization once, sends BOTH
 * requests of its pair under exactly that context, and names exactly the
 * handle its own exchange returned. A replayed request (src/utils/axios
 * rewrites Authorization on its 401 refresh path and dispatches again) is
 * refused before it leaves the browser, so a handle is never sent under any
 * bearer other than the one it was issued to.
 *
 * Handles are reused in memory only, within a single bearer + organization,
 * and only while they can still back a full grant. Nothing is persisted, an
 * expired record is never stretched, and any context change drops all of it.
 * Sharing one in-flight exchange is an optimization inside this tab; other
 * tabs exchange on their own and still work.
 */

export const MEDIA_SESSION_HEADER = "X-Attachment-Media-Session";
// Axios hands over same-origin response headers with lowercase names.
const HANDLE_RESPONSE_HEADER = "x-attachment-media-session";
const EXPIRY_RESPONSE_HEADER = "x-attachment-media-expires-at";
// The documented fixed session lifetime; no reply can buy a longer reuse.
const SESSION_MAX_MS = 300000;
// A grant lives at most 60 s and never past its session. A handle is reused
// only while it can back one full grant plus that grant's renewal margin.
export const HANDLE_MIN_REMAINING_MS = 90000;
// Issuance bound per tab, well below the backend's 60/min per access row and
// organization (a limit every tab of the same login shares).
export const MAX_EXCHANGES_PER_MINUTE = 10;
const MINUTE_MS = 60000;

class MediaSessionUnavailable extends Error {
  constructor(reason) {
    super(`Attachment media session unavailable: ${reason}`);
    this.name = "MediaSessionUnavailable";
  }
}

let context = null; // { authorization, organization, generation }
let generation = 0;
let reusable = null; // { handle, usableUntil, generation }
let pending = null; // { generation, controller, promise }
let issued = []; // start times of exchanges within the last minute
const listeners = new Set();

function readContext() {
  const common = axios?.defaults?.headers?.common || {};
  const bearer = common.Authorization;
  const organization = common["X-Organization-Id"];
  return {
    authorization:
      typeof bearer === "string" && /^Bearer \S+$/.test(bearer) ? bearer : null,
    organization:
      typeof organization === "string" && organization ? organization : null,
  };
}

function drop() {
  reusable = null;
  pending?.controller.abort();
  pending = null;
}

function notify() {
  queueMicrotask(() => listeners.forEach((listener) => listener()));
}

// The bearer and organization that every app request carries are the source
// of truth. Any change to either, a token refresh included, opens a new
// generation.
function observe() {
  const { authorization, organization } = readContext();
  if (
    !context ||
    context.authorization !== authorization ||
    context.organization !== organization
  ) {
    const replaced = context !== null;
    generation += 1;
    context = Object.freeze({ authorization, organization, generation });
    drop();
    if (replaced) notify();
  }
  return context;
}

/** The tab's current bearer + organization, or null without a bearer. */
export function captureMediaContext() {
  const current = observe();
  return current.authorization ? current : null;
}

/** An opaque counter for hook keys; it never holds the bearer itself. */
export function mediaContextGeneration() {
  return observe().generation;
}

export function subscribeMediaContext(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function isCurrentMediaContext(captured) {
  return observe().generation === captured.generation;
}

/** Logout: forget every handle and apply no in-flight result. */
export function resetMediaSessions() {
  generation += 1;
  context = null;
  drop();
  issued = [];
  notify();
}
registerUserStoreReset("attachment-media", resetMediaSessions);

const headerValue = (headers, name) =>
  (typeof headers?.get === "function" ? headers.get(name) : headers?.[name]) ||
  null;

function pinned(captured) {
  // Axios runs this on every dispatch, a response interceptor's replay too.
  return function refuseReplacedContext(data, headers) {
    if (
      headerValue(headers, "Authorization") !== captured.authorization ||
      headerValue(headers, "X-Organization-Id") !== captured.organization ||
      !isCurrentMediaContext(captured)
    )
      throw new MediaSessionUnavailable("context replaced");
    return data;
  };
}

/**
 * The same-origin request config for one captured context. Explicit headers
 * stop a change to the global defaults from leaking into the pair, and the
 * guard refuses any dispatch whose bearer or organization is not the captured
 * one.
 */
export function pinnedRequestConfig(captured, signal, headers = {}) {
  const defaults = axios?.defaults?.transformRequest;
  return {
    // The media-session cookie has to be set on the app's own origin.
    // Deployments proxy these paths; never fall back to provider/object URLs.
    baseURL: window.location.origin,
    signal,
    withCredentials: true,
    xsrfCookieName: "csrftoken",
    xsrfHeaderName: "X-CSRFToken",
    headers: {
      "Cache-Control": "no-store",
      Authorization: captured.authorization,
      ...(captured.organization
        ? { "X-Organization-Id": captured.organization }
        : {}),
      ...headers,
    },
    transformRequest: [
      pinned(captured),
      ...(Array.isArray(defaults) ? defaults : defaults ? [defaults] : []),
    ],
  };
}

function parseExchange(response, captured) {
  if (response?.status !== 204)
    throw new MediaSessionUnavailable("unexpected exchange");
  const handle = mediaSessionHandleSchema.safeParse(
    headerValue(response.headers, HANDLE_RESPONSE_HEADER),
  );
  const expiry = timestampSchema.safeParse(
    headerValue(response.headers, EXPIRY_RESPONSE_HEADER),
  );
  if (!handle.success || !expiry.success)
    throw new MediaSessionUnavailable("missing or malformed handle");
  const now = Date.now();
  const usableUntil = Math.min(Date.parse(expiry.data), now + SESSION_MAX_MS);
  if (usableUntil - now < HANDLE_MIN_REMAINING_MS)
    throw new MediaSessionUnavailable("near-expired handle");
  return Object.freeze({
    handle: handle.data,
    usableUntil,
    generation: captured.generation,
  });
}

function admitExchange() {
  const now = Date.now();
  issued = issued.filter((at) => now - at < MINUTE_MS);
  if (issued.length >= MAX_EXCHANGES_PER_MINUTE) return false;
  issued.push(now);
  return true;
}

async function exchange(captured, signal) {
  // The contract body is AttachmentEmptyRequest, i.e. `{}`. An absent body
  // fails the development request-contract check before it is sent.
  const response = await axios.post(
    apiPath("/tracer/v1/attachment-media-sessions"),
    {},
    pinnedRequestConfig(captured, signal),
  );
  const record = parseExchange(response, captured);
  // A reply that arrives after the context changed is neither kept nor used.
  if (!isCurrentMediaContext(captured))
    throw new MediaSessionUnavailable("context replaced");
  reusable = record;
  return record;
}

function startExchange(captured) {
  const controller = new AbortController();
  const entry = { generation: captured.generation, controller, promise: null };
  pending = entry;
  entry.promise = exchange(captured, controller.signal).finally(() => {
    if (pending === entry) pending = null;
  });
  // Every waiter may abort; the shared exchange still settles without noise.
  entry.promise.catch(() => {});
  return entry;
}

function whenSettled(promise, signal) {
  if (!signal) return promise;
  if (signal.aborted)
    return Promise.reject(new MediaSessionUnavailable("aborted"));
  return new Promise((resolve, reject) => {
    const abort = () => reject(new MediaSessionUnavailable("aborted"));
    signal.addEventListener("abort", abort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener("abort", abort);
        reject(error);
      },
    );
  });
}

/**
 * A usable handle for exactly this captured context. `fresh` bypasses the
 * reusable record, for example after the gateway refused media on its session
 * (an evicted cookie or a revoked session). One caller aborting never cancels
 * the shared exchange, and a failed exchange is never cached.
 */
export function acquireMediaSession(captured, signal, { fresh = false } = {}) {
  if (!isCurrentMediaContext(captured))
    return Promise.reject(new MediaSessionUnavailable("context replaced"));
  if (
    !fresh &&
    reusable &&
    reusable.generation === captured.generation &&
    reusable.usableUntil - Date.now() >= HANDLE_MIN_REMAINING_MS
  )
    return Promise.resolve(reusable);
  if (!pending) {
    // When issuance is refused, the tab's working handle stays where it is.
    if (!admitExchange())
      return Promise.reject(new MediaSessionUnavailable("issuance bound"));
    startExchange(captured);
  }
  // Meanwhile a refused session is not handed to any other caller.
  if (fresh) reusable = null;
  return whenSettled(pending.promise, signal);
}

/** Stop reusing this exact record (its resolve failed or was foreign). */
export function discardMediaSession(record) {
  if (reusable === record) reusable = null;
}
