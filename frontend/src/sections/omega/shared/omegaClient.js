import { createAssertionMinter } from "./sessionAssertion";
import {
  OMEGA_STATE,
  OmegaError,
  describeBody,
  stateForStatus,
} from "./omegaStates";
import {
  customerCopy,
  isStaleAssertion,
  isWaitRetry,
  retryAfterSeconds,
} from "./omegaReasons";
import { checkSignInExpired as defaultCheckSignInExpired } from "./signInProbe";

/**
 * Data client for the Omega customer gateway, mounted same-origin at
 * /omega/api (services/omega-gateway). Each request carries a freshly minted
 * customer assertion with `credentials: "same-origin"` so an outer sign-in
 * proxy recognizes this site's session; the gateway itself drops cookies
 * before Omega and never forwards or logs them. No FutureAGI token or
 * workspace headers are sent (the assertion carries the scope).
 */
export const DEFAULT_OMEGA_API_BASE = "/omega/api";
export const MALFORMED_RESPONSE = "malformed_response";
// Distinct from every valid JSON value, including a JSON string or null.
const MALFORMED_BODY = Symbol("malformed_body");
const MALFORMED_HTML_BODY = Symbol("malformed_html_body");
const BASE_RE = /^(?:\/[A-Za-z0-9_-]+)+$/;
const PATH_RE = /^\/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*$/;
// A 503 that asked for a pause (verification_unavailable, a draining gateway)
// is retried once after at most this long; a longer Retry-After is shown.
const MAX_WAIT_RETRY_MS = 3000;

export function resolveOmegaApiBase(value) {
  return typeof value === "string" && BASE_RE.test(value)
    ? value
    : DEFAULT_OMEGA_API_BASE;
}

function checkPath(path) {
  if (
    typeof path !== "string" ||
    !PATH_RE.test(path) ||
    path.startsWith("//")
  ) {
    throw new TypeError(
      `omegaFetch expects a gateway route such as "/workspace/deployments", got ${JSON.stringify(path)}`,
    );
  }
  if (
    path
      .split("?")[0]
      .split("/")
      .some((segment) => segment === "." || segment === "..")
  ) {
    throw new TypeError("omegaFetch routes must not contain . or .. segments");
  }
}

function withQuery(path, query) {
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null && value !== "")
      params.set(key, String(value));
  }
  const text = params.toString();
  return text ? `${path}${path.includes("?") ? "&" : "?"}${text}` : path;
}

async function readBody(response) {
  if (response.status === 204) return null;
  const text = await response.text();
  if (!text) return null;
  if ((response.headers.get("content-type") || "").includes("json")) {
    try {
      return JSON.parse(text);
    } catch {
      return response.ok ? MALFORMED_BODY : { message: text };
    }
  }
  if (response.ok) {
    return isHtmlResponse(response, text)
      ? MALFORMED_HTML_BODY
      : MALFORMED_BODY;
  }
  return text;
}

/** Ends as soon as nobody wants the answer any more. */
const unlessAborted = (promise, signal) =>
  signal
    ? new Promise((resolve, reject) => {
        const stop = () => reject(abortError());
        if (signal.aborted) stop();
        signal.addEventListener("abort", stop, { once: true });
        promise
          .then(resolve, reject)
          .finally(() => signal.removeEventListener("abort", stop));
      })
    : promise;

function isRetrySafe(method, headers) {
  return (
    method === "GET" ||
    Boolean(headers["Idempotency-Key"] || headers["idempotency-key"])
  );
}

function isHtmlResponse(response, parsed) {
  const type = (response?.headers?.get?.("content-type") || "").toLowerCase();
  if (type.includes("text/html")) return true;
  return typeof parsed === "string" && /^\s*<(?:!doctype|html)\b/i.test(parsed);
}

function isOldWorkerOffline(response, parsed) {
  if (response?.status !== 503) return false;
  const type = (response?.headers?.get?.("content-type") || "").toLowerCase();
  if (type.includes("json")) return false;
  return typeof parsed === "string" && parsed.trim() === "Offline";
}

function isNonJsonAuthChallenge(response) {
  if (response?.status !== 401 && response?.status !== 403) return false;
  const type = (response?.headers?.get?.("content-type") || "").toLowerCase();
  return !type.includes("json");
}

function noGatewayJsonAnswer(response, parsed) {
  return (
    isHtmlResponse(response, parsed) ||
    isOldWorkerOffline(response, parsed) ||
    isNonJsonAuthChallenge(response)
  );
}

/**
 * @param {{ basePath?: string, fetchImpl?: typeof fetch, mintAssertion?: () => Promise<{token: string}> }} [deps]
 */
export function createOmegaClient({
  basePath = resolveOmegaApiBase(import.meta.env?.VITE_OMEGA_API_BASE),
  fetchImpl,
  mintAssertion = createAssertionMinter(),
  sleep = pause,
  checkSignInExpired = () =>
    defaultCheckSignInExpired({
      ...(fetchImpl ? { fetchImpl } : {}),
      basePath,
    }),
} = {}) {
  const runFetch = fetchImpl ?? ((...args) => globalThis.fetch(...args));
  /**
   * omegaFetch(path, init) never throws for HTTP or network failures; it
   * resolves `{ ok: true, status, data, headers, response }` or
   * `{ ok: false, state, status, code, reason, title, message, retryAfter }`.
   * Aborts reject.
   *
   * `message` and `title` are always Future AGI copy (omegaReasons.js): a 401
   * or 403 never carries the server's words, and any other server message is
   * kept only when it passes the COPY1 check. `retryAfter` is in seconds.
   *
   * A stale one-use key (expired, replayed, or minted before a role change)
   * is replaced once at once; a 503 that asks for a short pause is retried
   * once after it. Both only for GET or a request with an Idempotency-Key.
   *
   * init: fetch options plus `json` (body object), `query` (object),
   * `raw` (resolve with the unread Response for streams), `onSend` (called
   * each time the request goes out, after its key is minted: a stream times
   * its first byte from there, not from before a slow mint) and `onAnswer`
   * (called with each Response as it arrives, before any retry pause or
   * re-mint: a stream stops timing a request that has been answered).
   */
  async function omegaFetch(path, init = {}) {
    checkPath(path);
    const {
      json,
      query,
      raw,
      onSend,
      onAnswer,
      headers: extraHeaders,
      ...rest
    } = init;
    const method = String(rest.method || "GET").toUpperCase();
    const headers = {
      Accept: raw ? "text/event-stream" : "application/json",
      ...(extraHeaders || {}),
    };
    let body = rest.body;
    if (json !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(json);
    }
    const url = `${basePath}${withQuery(path, query)}`;
    let retried = false;
    for (;;) {
      let assertion;
      try {
        assertion = await unlessAborted(
          mintAssertion({ changes: method !== "GET" }),
          rest.signal,
        );
      } catch (error) {
        if (error instanceof OmegaError) {
          const fields = fieldsOf(error);
          if (
            !fields.signInExpired &&
            (error.status === null ||
              error.code === "invalid_session_exchange_response")
          ) {
            if (await checkSignInExpired()) fields.signInExpired = true;
          }
          return { ok: false, ...fields };
        }
        throw error;
      }
      let response;
      onSend?.();
      try {
        response = await runFetch(url, {
          ...rest,
          method,
          body,
          credentials: "same-origin",
          headers: { ...headers, Authorization: `Bearer ${assertion.token}` },
        });
      } catch (error) {
        if (error?.name === "AbortError") throw error;
        const signInExpired = await checkSignInExpired();
        return failure({
          status: null,
          code: "network_error",
          fallbackState: OMEGA_STATE.UNAVAILABLE,
          signInExpired,
        });
      }
      onAnswer?.(response);
      if (response.ok) {
        if (raw)
          return {
            ok: true,
            status: response.status,
            headers: response.headers,
            response,
          };
        const data = await readBody(response);
        if (data === MALFORMED_BODY || data === MALFORMED_HTML_BODY) {
          const signInExpired =
            data === MALFORMED_HTML_BODY ? await checkSignInExpired() : false;
          return failure({
            status: response.status,
            code: MALFORMED_RESPONSE,
            fallbackState: OMEGA_STATE.ERROR,
            signInExpired,
          });
        }
        return {
          ok: true,
          status: response.status,
          data,
          headers: response.headers,
          response,
        };
      }
      const parsed = await readBody(response).catch(() => null);
      const { code, message, reason, detail, rawDetail } = describeBody(parsed);
      const { status } = response;
      const retryAfter = retryAfterSeconds(
        response.headers.get("retry-after"),
        parsed,
      );
      const safe = !retried && isRetrySafe(method, headers);
      if (safe && isStaleAssertion(status, code, reason, parsed)) {
        retried = true;
        continue;
      }
      if (
        safe &&
        isWaitRetry(status, code, reason) &&
        (retryAfter ?? 1) * 1000 <= MAX_WAIT_RETRY_MS
      ) {
        retried = true;
        await sleep((retryAfter ?? 1) * 1000, rest.signal);
        if (rest.signal?.aborted) throw abortError();
        continue;
      }
      const signInExpired = noGatewayJsonAnswer(response, parsed)
        ? await checkSignInExpired()
        : false;
      return failure({
        status,
        code,
        reason,
        detail,
        rawDetail,
        serverMessage: message,
        fallbackState: stateForStatus(status),
        retryAfter,
        signInExpired,
      });
    }
  }

  /** Resolve with data or throw an OmegaError (for react-query and friends). */
  async function omegaJson(path, init) {
    const result = await omegaFetch(path, init);
    if (!result.ok) throw new OmegaError(result);
    return result.data;
  }

  return { omegaFetch, omegaJson, basePath };
}

/** A typed `{ ok: false }` result whose words are always Future AGI copy. */
export function failure({
  status = null,
  code = null,
  reason = null,
  detail = null,
  rawDetail = null,
  serverMessage = null,
  fallbackState,
  retryAfter = null,
  signInExpired = false,
}) {
  const copy = customerCopy({
    status,
    code,
    reason,
    detail,
    serverMessage,
    fallbackState,
    retryAfter,
  });
  return {
    ok: false,
    state: copy.state,
    status,
    code: code || null,
    reason: reason || null,
    title: copy.title,
    message: copy.message,
    retryAfter: retryAfter ?? null,
    ...(rawDetail ? { detail: rawDetail } : {}),
    ...(signInExpired ? { signInExpired: true } : {}),
  };
}

/** A missing or non-array list is a failed response, not an empty result. */
export function requireList(body, key) {
  if (Array.isArray(body?.[key])) return body[key];
  throw new OmegaError(
    failure({
      code: MALFORMED_RESPONSE,
      fallbackState: OMEGA_STATE.ERROR,
    }),
  );
}

function fieldsOf(error) {
  return {
    state: error.state,
    status: error.status,
    code: error.code,
    reason: error.reason ?? null,
    title: error.title ?? null,
    message: error.message,
    retryAfter: error.retryAfter ?? null,
    ...(error.detail ? { detail: error.detail } : {}),
    ...(error.signInExpired ? { signInExpired: true } : {}),
  };
}

function abortError() {
  return new DOMException("The operation was aborted.", "AbortError");
}

function pause(ms, signal) {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });
}

const defaultClient = createOmegaClient();

/** omegaFetch(path, init) against /omega/api with a fresh customer assertion per request. */
export const omegaFetch = defaultClient.omegaFetch;
export const omegaJson = defaultClient.omegaJson;
