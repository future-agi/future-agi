// The question to the Omega gateway, asked as the page loads.
//
// An install that leaves VITE_OMEGA_CONSOLE unset shows the Omega tabs only
// where an Omega gateway answers on this origin (flags.js). The gateway
// answers GET <base>/healthz itself, before any session or upstream, with
// 200 application/json {"live": true} (services/omega-gateway/src/server.mjs,
// its /healthz probe). Two answers mean no gateway, and no failed request
// where the stack is ours:
//   - the UI's own nginx answers exactly this path with 200 {"live": false}
//     (frontend/nginx.conf, deploy/standalone/nginx.conf and the chart's
//     templates/frontend/configmap.yaml); an edge that routes /omega/api to a
//     gateway answers first;
//   - an SPA host answers 200 with index.html (vercel.json, the Vite dev
//     server, whose fallback needs Accept */*, which is why no Accept header
//     is sent), so the status alone is never enough.
// So does a 404. A 401, a 403 or a redirect comes from a sign-in proxy in front
// of this origin: the state is SIGN_IN_EXPIRED, asked again like SILENT. Any
// other answer (a 408, a JSON that is not the gateway's, one cut off in the
// middle) can be a moment's: it counts as no answer GATEWAY_PROBE_ODD_ANSWERS
// times, and as no gateway after that.
// No answer says nothing about the install: a lost connection, a busy or
// restarting server (429, 5xx), or a slow one (GATEWAY_PROBE_TIMEOUT_MS). Then
// the state is SILENT, and the question is asked again by itself until there is
// an answer (GATEWAY_PROBE_AGAIN_MS).
// main.jsx starts the question as the app boots and renders at once. The
// state is a small store: CHECKING until the first question ends, then UP for
// the page's life, DOWN, or SILENT until one of those. DOWN is asked again only
// while the page that says so is open (watchGateway). The router and the nav
// read the state through useOmegaConsole.js and build again when it changes.

import { useSyncExternalStore } from "react";

import { HEALTHZ_PROBE, probeSignInHealthz } from "../shared/signInProbe";

const DEFAULT_OMEGA_API_BASE = "/omega/api";
// The rule of shared/omegaClient.js resolveOmegaApiBase. Not imported from
// there: that module builds its default client when it loads.
const BASE_RE = /^(?:\/[A-Za-z0-9_-]+)+$/;

export const GATEWAY_PROBE_TIMEOUT_MS = 2000;
// The first question holds the landing page, a later one holds nothing: it
// may wait for a slow server. Each one that waited in vain doubles the next
// one's time, up to the longest, where a proxy gives up by itself (504).
export const GATEWAY_PROBE_LATER_TIMEOUT_MS = 10000;
export const GATEWAY_PROBE_LONGEST_TIMEOUT_MS = 60000;
// The pauses before the question is asked again; the last one repeats.
export const GATEWAY_PROBE_AGAIN_MS = Object.freeze([
  1000, 2000, 4000, 8000, 15000, 30000,
]);
// Odd answers that count as none, and how often DOWN is asked again while the
// page that says so is open.
export const GATEWAY_PROBE_ODD_ANSWERS = 2;
export const GATEWAY_PROBE_WATCH_MS = 30000;

export const GATEWAY_STATE = Object.freeze({
  // Never asked: a set switch, or a unit test that did not ask.
  IDLE: "idle",
  CHECKING: "checking",
  UP: "up",
  DOWN: "down",
  // No answer yet; asked again by itself.
  SILENT: "silent",
  // A sign-in proxy in front of this origin redirected or challenged the probe.
  SIGN_IN_EXPIRED: "sign-in-expired",
});

// What a question can end with besides UP, DOWN and SILENT.
const ODD = "odd";
const TIMED_OUT = "timed out";

let state = GATEWAY_STATE.IDLE;
let settling = null;
// The timer of the next question, and the question that is out.
let nextQuestion = null;
let asking = null;
let askedAt = 0;
// The person's own question beside that one (askGatewayNow).
let beside = null;
// Odd answers so far, later questions that timed out, and the last answer's time.
let oddAnswers = 0;
let timeouts = 0;
let answeredAt = 0;
// Bumped by resetGatewayProbe(), so an answer that lands after a reset (a
// test that left its probe out) never writes into the next one's state.
let generation = 0;
const listeners = new Set();

function setState(next) {
  if (state === next) return;
  state = next;
  listeners.forEach((listener) => listener());
}

/** `<base>/healthz` on the data client's base (VITE_OMEGA_API_BASE, else /omega/api). */
export function gatewayProbeUrl(base = import.meta.env?.VITE_OMEGA_API_BASE) {
  const root =
    typeof base === "string" && BASE_RE.test(base)
      ? base
      : DEFAULT_OMEGA_API_BASE;
  return `${root}/healthz`;
}

const NON_JSON_OK = Symbol("non_json_ok");
const ODD_NON_JSON_OK = Symbol("odd_non_json_ok");
const MAYBE_PROXY_SILENT = Symbol("maybe_proxy_silent");

async function readAnswer(response) {
  if (response?.status === 401 || response?.status === 403) {
    return GATEWAY_STATE.SIGN_IN_EXPIRED;
  }
  const type = (response?.headers?.get?.("content-type") || "").toLowerCase();
  if (response?.status === 503 && !type.includes("json")) {
    const text =
      typeof response.text === "function"
        ? await response.text().catch(() => "")
        : "";
    if (text.trim() === "Offline") return MAYBE_PROXY_SILENT;
    return GATEWAY_STATE.SILENT;
  }
  if (response?.status === 429 || response?.status >= 500) {
    return GATEWAY_STATE.SILENT;
  }
  if (response?.status === 404) return GATEWAY_STATE.DOWN;
  if (!response?.ok) return ODD;
  if (!type.includes("json")) {
    return type.includes("html") ? NON_JSON_OK : ODD_NON_JSON_OK;
  }
  const body = await response.json();
  if (body?.live === true) return GATEWAY_STATE.UP;
  return body?.live === false ? GATEWAY_STATE.DOWN : ODD;
}

/**
 * Ask once. Resolves UP only for a 2xx JSON answer whose `live` is true,
 * SIGN_IN_EXPIRED when a sign-in proxy redirects or refuses `/healthz`,
 * SILENT when there was no answer (network error, 429, 5xx, timeout), DOWN for
 * any other answer. Never rejects.
 */
export async function askGateway(options) {
  const answer = await question(options);
  if (answer === TIMED_OUT) return GATEWAY_STATE.SILENT;
  return answer === ODD ? GATEWAY_STATE.DOWN : answer;
}

function question({
  fetchImpl,
  timeoutMs = GATEWAY_PROBE_TIMEOUT_MS,
  url = gatewayProbeUrl(),
} = {}) {
  const runFetch = fetchImpl ?? ((...args) => globalThis.fetch(...args));
  return new Promise((resolve) => {
    const startedAt = Date.now();
    let timer = null;
    let done = false;
    const finish = (answer) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve(answer);
    };
    const checkProxy = (fallback) => {
      if (done) return;
      const remaining = Math.max(1, timeoutMs - (Date.now() - startedAt));
      probeSignInHealthz({
        ...(fetchImpl ? { fetchImpl } : {}),
        url,
        timeoutMs: remaining,
      }).then(
        (outcome) => {
          if (outcome === HEALTHZ_PROBE.EXPIRED) {
            finish(GATEWAY_STATE.SIGN_IN_EXPIRED);
          } else if (outcome === HEALTHZ_PROBE.LIVE) {
            finish(GATEWAY_STATE.UP);
          } else if (outcome === HEALTHZ_PROBE.SILENT) {
            finish(GATEWAY_STATE.SILENT);
          } else {
            finish(fallback);
          }
        },
        () => finish(GATEWAY_STATE.SILENT),
      );
    };
    const controller =
      typeof AbortController === "function" ? new AbortController() : null;
    // The timer settles the answer even when a fetch ignores the abort.
    timer = setTimeout(() => {
      controller?.abort();
      finish(TIMED_OUT);
    }, timeoutMs);
    try {
      Promise.resolve(
        runFetch(url, {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          signal: controller?.signal,
        }),
      )
        .then(readAnswer)
        .then(
          (answer) => {
            if (answer === NON_JSON_OK) {
              checkProxy(GATEWAY_STATE.DOWN);
              return;
            }
            if (answer === ODD_NON_JSON_OK) {
              checkProxy(ODD);
              return;
            }
            if (answer === MAYBE_PROXY_SILENT) {
              checkProxy(GATEWAY_STATE.SILENT);
              return;
            }
            finish(answer);
          },
          // A body that is not JSON is an answer; a lost connection may be a
          // cross-origin redirect from a sign-in proxy, checked with manual.
          (error) => {
            if (error instanceof SyntaxError) {
              finish(ODD);
              return;
            }
            if (done || controller?.signal?.aborted) {
              finish(GATEWAY_STATE.SILENT);
              return;
            }
            checkProxy(GATEWAY_STATE.SILENT);
          },
        );
    } catch {
      // This browser cannot ask at all.
      finish(GATEWAY_STATE.DOWN);
    }
  });
}

/** This page's state: IDLE, CHECKING, UP, DOWN or SILENT. */
export function gatewayProbeState() {
  return state;
}

/** Called after every change of state; returns the unsubscribe function. */
export function subscribeGatewayProbe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The state, re-rendering the caller when it changes. */
export function useGatewayProbeState() {
  return useSyncExternalStore(
    subscribeGatewayProbe,
    gatewayProbeState,
    gatewayProbeState,
  );
}

// One question and, when nothing answered, the timer of the next one. `turn` is
// the pause that comes then.
function ask(options, turn) {
  const asked = generation;
  clearTimeout(nextQuestion);
  askedAt = Date.now();
  asking = question(options).then((answer) => {
    if (asked !== generation) return state;
    asking = null;
    // The person's own question was faster.
    if (state === GATEWAY_STATE.UP) return state;
    answeredAt = Date.now();
    if (answer === TIMED_OUT && options?.later) timeouts += 1;
    const next = stateAfter(answer);
    // A lost question says nothing against an earlier answer.
    if (state === GATEWAY_STATE.DOWN && next === GATEWAY_STATE.SILENT) {
      return state;
    }
    setState(next);
    if (next === GATEWAY_STATE.SILENT || next === GATEWAY_STATE.SIGN_IN_EXPIRED)
      askLater(turn);
    return state;
  });
  return asking;
}

function stateAfter(answer) {
  if (answer === TIMED_OUT) return GATEWAY_STATE.SILENT;
  if (answer !== ODD) return answer;
  oddAnswers += 1;
  return oddAnswers > GATEWAY_PROBE_ODD_ANSWERS
    ? GATEWAY_STATE.DOWN
    : GATEWAY_STATE.SILENT;
}

// A question that holds nothing.
function askPatiently(turn) {
  const timeoutMs = Math.min(
    GATEWAY_PROBE_LATER_TIMEOUT_MS * 2 ** timeouts,
    GATEWAY_PROBE_LONGEST_TIMEOUT_MS,
  );
  return ask({ timeoutMs, later: true }, turn);
}

function askLater(turn) {
  const last = GATEWAY_PROBE_AGAIN_MS.length - 1;
  nextQuestion = setTimeout(() => {
    // A tab nobody looks at waits for its turn, and asks nothing.
    if (document.visibilityState === "hidden") askLater(turn);
    else askPatiently(turn + 1);
  }, GATEWAY_PROBE_AGAIN_MS[Math.min(turn, last)]);
}

/**
 * Ask the gateway for this page. The state is CHECKING as soon as this
 * returns. Later calls return the same promise, which resolves to the state
 * after the first question (UP, DOWN or SILENT) and never rejects.
 */
export function settleGatewayProbe(options) {
  if (!settling) {
    setState(GATEWAY_STATE.CHECKING);
    settling = ask(options, 0);
  }
  return settling;
}

/**
 * The person's own "Try again" while the state is SILENT or SIGN_IN_EXPIRED: ask
 * now. A patient question that is out may hang although the server is well again,
 * so a short one is asked beside it; only its yes counts. Resolves to the state after
 * GATEWAY_PROBE_LATER_TIMEOUT_MS at the latest, so the person can try again
 * while the patient question still waits.
 */
export function askGatewayNow() {
  if (state !== GATEWAY_STATE.SILENT && state !== GATEWAY_STATE.SIGN_IN_EXPIRED)
    return Promise.resolve(state);
  if (!asking) askPatiently(0);
  else if (!beside && Date.now() - askedAt >= GATEWAY_PROBE_TIMEOUT_MS) {
    const asked = generation;
    beside = question({ timeoutMs: GATEWAY_PROBE_LATER_TIMEOUT_MS }).then(
      (answer) => {
        if (asked !== generation) return;
        beside = null;
        if (answer !== GATEWAY_STATE.UP) return;
        clearTimeout(nextQuestion);
        setState(GATEWAY_STATE.UP);
      },
    );
  }
  const longEnough = new Promise((resolve) => {
    setTimeout(resolve, GATEWAY_PROBE_LATER_TIMEOUT_MS);
  });
  return Promise.race([asking, beside ?? longEnough]).then(() => state);
}

/**
 * For the page that says "no gateway", while it is open: ask again, so that it
 * opens by itself when a gateway answers after all. Asks nothing in any other
 * state (a set switch), and not from a hidden tab. Returns the function that
 * ends it.
 */
export function watchGateway() {
  const look = () => {
    if (state !== GATEWAY_STATE.DOWN || asking) return;
    if (document.visibilityState === "hidden") return;
    askPatiently(0);
  };
  if (Date.now() - answeredAt >= GATEWAY_PROBE_WATCH_MS) look();
  const timer = setInterval(look, GATEWAY_PROBE_WATCH_MS);
  return () => clearInterval(timer);
}

/** Tests only: forget this page's answer (subscribers are not called). */
export function resetGatewayProbe() {
  generation += 1;
  clearTimeout(nextQuestion);
  asking = null;
  beside = null;
  oddAnswers = 0;
  timeouts = 0;
  answeredAt = 0;
  state = GATEWAY_STATE.IDLE;
  settling = null;
}
