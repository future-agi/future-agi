import {
  EMBED_MESSAGE,
  FRAME_ALLOW,
  FRAME_CLASS,
  agentsRequestMessage,
  parseChildMessage,
} from "src/sections/omega/embed";
import { studioFrameSrc } from "src/sections/omega/studio/connect-link";

/**
 * Local agents through the Studio bridge (FA-AGENTS-BRIDGE-SPEC-r1): read-only
 * messages on omega-embed/1, so the Omega server key never leaves the Studio
 * frame.
 *   FA -> Studio  { type: "embed.agents.request", id, op: "list" }
 *                 { type: "embed.agents.request", id, op: "get", agentId }
 *   Studio -> FA  { type: "embed.agents.result", id, op: "list", agents }
 *                 { type: "embed.agents.result", id, op: "get", agent }
 *                 { type: "embed.agents.refused", id, refusal: { code, ... } }
 * Requests go to the frame's window at the saved connection's exact origin,
 * never "*". An answer counts only when it comes from that frame's window, at
 * that exact origin, with the id of a request still waiting, validated through
 * parseChildMessage. Nothing here reads, holds or sends a key or token.
 */
export const AGENTS_MESSAGE = Object.freeze({
  request: EMBED_MESSAGE["agents.request"],
  result: EMBED_MESSAGE["agents.result"],
  refused: EMBED_MESSAGE["agents.refused"],
});

export const AGENTS_REFUSAL = Object.freeze({
  originRefused: "STUDIO_EMBED_ORIGIN_REFUSED",
  requestInvalid: "STUDIO_EMBED_REQUEST_INVALID",
  notReady: "STUDIO_EMBED_NOT_READY",
  agentNotFound: "STUDIO_EMBED_AGENT_NOT_FOUND",
  agentsUnavailable: "STUDIO_EMBED_AGENTS_UNAVAILABLE",
});

/** Studio answers within 10 s; FA waits 12 s in all, hello and retries included. */
export const BRIDGE_TIMEOUT_MS = 12_000;

/**
 * A Studio that knows the question answers within this time as a rule, also
 * when it is not ready or cannot read its server. After a longer silence it is
 * taken for one from before the question.
 */
export const SILENT_AFTER_MS = 5_000;

/** Waits between NOT_READY answers; the last one repeats until the timeout. */
export const NOT_READY_BACKOFF_MS = Object.freeze([250, 500, 1000, 2000]);

export const BRIDGE_FRAME_TEST_ID = "studio-agents-frame";

const REQUEST_ID = /^[A-Za-z0-9_-]{1,64}$/;

/** What the bridge answered when it was not a result. */
export class StudioBridgeAnswer extends Error {
  constructor(outcome, code = null) {
    super(`Studio agents bridge: ${outcome}${code ? ` (${code})` : ""}`);
    this.name = "StudioBridgeAnswer";
    /** "refused" | "timeout" | "unanswered" | "malformed" | "not-ready" */
    this.outcome = outcome;
    this.code = code;
  }
}

let sequence = 0;
function randomPart() {
  const bytes = new Uint8Array(8);
  globalThis.crypto.getRandomValues(bytes);
  return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** A fresh request id: [A-Za-z0-9_-], at most 64 characters. */
export function newRequestId() {
  sequence = (sequence + 1) % Number.MAX_SAFE_INTEGER;
  const id = `fa-agents-${sequence.toString(36)}-${randomPart()}`;
  return REQUEST_ID.test(id) ? id : `fa-agents-${randomPart()}`;
}

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/** Whether an iframe shows Studio for this origin in embed mode. */
function isStudioFrameFor(frame, origin) {
  const src = frame.getAttribute("src");
  if (!src) return false;
  try {
    const url = new URL(src, frame.ownerDocument.baseURI);
    return url.origin === origin && url.searchParams.get("embed") === "1";
  } catch {
    return false;
  }
}

function hideFrame(frame) {
  Object.assign(frame.style, {
    position: "fixed",
    top: "0px",
    left: "0px",
    width: "0px",
    height: "0px",
    border: "0px",
    opacity: "0",
    pointerEvents: "none",
  });
}

/**
 * The frame the bridge talks to. A Studio frame already on the page for the
 * same origin (the Studio tab's) is used as it is; otherwise one hidden frame
 * is mounted for the saved connection while anything holds it, and removed
 * when the last holder lets go.
 */
export function createStudioFrameHost({
  doc = globalThis.document,
  hostWindow = globalThis.window,
} = {}) {
  let hidden = null; // { url, origin, frame, greeted, hello, onMessage }
  let holders = 0;

  function removeHidden() {
    if (!hidden) return;
    hostWindow.removeEventListener("message", hidden.onMessage);
    hidden.frame.remove();
    hidden = null;
  }

  function mountHidden(server) {
    if (hidden && hidden.origin === server.origin && hidden.url === server.url)
      return hidden;
    removeHidden();
    const frame = doc.createElement("iframe");
    // Today's Studio frame attributes (EmbeddedSurface): no sandbox, the
    // loopback permissions, no referrer, kept out of session replay.
    frame.setAttribute("src", studioFrameSrc(server.url));
    frame.setAttribute("allow", FRAME_ALLOW);
    frame.setAttribute("referrerpolicy", "no-referrer");
    frame.setAttribute("class", FRAME_CLASS);
    frame.setAttribute("title", "Omega Studio (local agents)");
    frame.setAttribute("aria-hidden", "true");
    frame.setAttribute("tabindex", "-1");
    frame.setAttribute("data-testid", BRIDGE_FRAME_TEST_ID);
    hideFrame(frame);
    let said;
    const entry = {
      url: server.url,
      origin: server.origin,
      frame,
      greeted: false,
      hello: new Promise((resolve) => {
        said = resolve;
      }),
      onMessage: (event) => {
        if (
          event.source !== frame.contentWindow ||
          event.origin !== server.origin
        )
          return;
        const message = parseChildMessage(event.data);
        if (message?.type !== EMBED_MESSAGE.hello) return;
        entry.greeted = true;
        said();
      },
    };
    hostWindow.addEventListener("message", entry.onMessage);
    doc.body.appendChild(frame);
    hidden = entry;
    return entry;
  }

  function studioTabFrame(origin) {
    return [...doc.querySelectorAll("iframe")].find(
      (frame) =>
        frame !== hidden?.frame &&
        frame.contentWindow &&
        isStudioFrameFor(frame, origin),
    );
  }

  return {
    /**
     * Keep a frame for `server` while held; returns the release. The hidden
     * frame is mounted only when no Studio tab frame for that origin is on
     * the page, and removed when the last holder lets go.
     */
    hold(server) {
      holders += 1;
      if (!studioTabFrame(server.origin)) mountHidden(server);
      let released = false;
      return () => {
        if (released) return;
        released = true;
        holders -= 1;
        if (holders <= 0) {
          holders = 0;
          removeHidden();
        }
      };
    },
    /**
     * The window to ask and a promise of its readiness: the Studio tab's
     * frame at once, or the hidden frame once it said hello.
     */
    resolve(server) {
      const tab = studioTabFrame(server.origin);
      if (tab) return { target: () => tab.contentWindow, ready: null };
      const entry = mountHidden(server);
      return {
        target: () => entry.frame.contentWindow,
        ready: entry.greeted ? null : entry.hello,
      };
    },
  };
}

const abortReason = (signal) =>
  signal.reason ?? new DOMException("Aborted", "AbortError");

/** Throws when the read was already cancelled. */
const stopIfAborted = (signal) => {
  if (signal?.aborted) throw abortReason(signal);
};

/** Waits `ms` unless the signal aborts first. */
const pause = (ms, signal) =>
  new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortReason(signal));
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(abortReason(signal));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });

/**
 * One request and its answer: resolves with the answer's data, or null when
 * no answer came in `ms`.
 */
function exchange({ hostWindow, target, origin, message, ms, signal }) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortReason(signal));
      return;
    }
    const win = target();
    if (!win) {
      resolve(null);
      return;
    }
    let timer = null;
    const finish = (value, error) => {
      clearTimeout(timer);
      hostWindow.removeEventListener("message", onMessage);
      signal?.removeEventListener("abort", onAbort);
      if (error) reject(error);
      else resolve(value);
    };
    function onMessage(event) {
      if (event.source !== win || event.origin !== origin) return;
      const parsed = parseChildMessage(event.data);
      if (parsed) {
        if (
          (parsed.type !== AGENTS_MESSAGE.result &&
            parsed.type !== AGENTS_MESSAGE.refused) ||
          parsed.id !== message.id
        )
          return;
        finish(parsed);
        return;
      }
      const data = event.data;
      if (
        isRecord(data) &&
        data.id === message.id &&
        (data.type === AGENTS_MESSAGE.result ||
          data.type === AGENTS_MESSAGE.refused)
      ) {
        finish(null, new StudioBridgeAnswer("malformed"));
      }
    }
    function onAbort() {
      finish(null, abortReason(signal));
    }
    hostWindow.addEventListener("message", onMessage);
    signal?.addEventListener("abort", onAbort, { once: true });
    timer = setTimeout(() => finish(null), Math.max(0, ms));
    win.postMessage(message, origin);
  });
}

/**
 * Asks Studio once per call, retrying NOT_READY with backoff, all within
 * `timeoutMs`. Resolves with the result's data; rejects with a
 * StudioBridgeAnswer (or the signal's abort).
 */
export function createStudioAgentsBridge({
  frames,
  hostWindow = globalThis.window,
  timeoutMs = BRIDGE_TIMEOUT_MS,
  backoffMs = NOT_READY_BACKOFF_MS,
  newId = newRequestId,
} = {}) {
  async function ask(server, request, { signal } = {}) {
    stopIfAborted(signal);
    const deadline = Date.now() + timeoutMs;
    const left = () => deadline - Date.now();
    const { target, ready } = frames.resolve(server);
    if (ready) {
      let timer;
      const greeted = await Promise.race([
        ready.then(() => true),
        new Promise((resolve) => {
          timer = setTimeout(() => resolve(false), Math.max(0, left()));
        }),
        signal
          ? new Promise((_, reject) =>
              signal.addEventListener(
                "abort",
                () =>
                  reject(
                    signal.reason ?? new DOMException("Aborted", "AbortError"),
                  ),
                { once: true },
              ),
            )
          : new Promise(() => {}),
      ]).finally(() => clearTimeout(timer));
      if (!greeted) throw new StudioBridgeAnswer("timeout");
    }
    for (let attempt = 0; ; attempt += 1) {
      if (left() <= 0) throw new StudioBridgeAnswer("timeout");
      const message = agentsRequestMessage(
        newId(),
        request.op,
        request.agentId,
      );
      const askedAt = Date.now();
      const answer = await exchange({
        hostWindow,
        target,
        origin: server.origin,
        message,
        ms: left(),
        signal,
      });
      if (!answer)
        throw new StudioBridgeAnswer(
          attempt === 0 && Date.now() - askedAt >= SILENT_AFTER_MS
            ? "unanswered"
            : "timeout",
        );
      if (answer.type === AGENTS_MESSAGE.result) {
        if (answer.op !== request.op) throw new StudioBridgeAnswer("malformed");
        return answer;
      }
      const code = answer.refusal.code;
      if (code !== AGENTS_REFUSAL.notReady)
        throw new StudioBridgeAnswer("refused", code);
      const wait = backoffMs[Math.min(attempt, backoffMs.length - 1)];
      if (left() <= wait) {
        await pause(Math.max(0, left()), signal);
        throw new StudioBridgeAnswer("not-ready", code);
      }
      await pause(wait, signal);
    }
  }

  return {
    list: (server, options) => ask(server, { op: "list" }, options),
    get: (server, agentId, options) =>
      ask(server, { op: "get", agentId }, options),
  };
}

// StudioAgentListItem (PROTO-1275-1276), read leniently: only the protocol's
// fields are kept, unknown ones are dropped, and environments[].source is an
// open string (today "local-docker" | "hosted" | null; "observe" follows).
const text = (value) => (typeof value === "string" ? value : null);
const number = (value) =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

function parseOwner(owner) {
  if (!isRecord(owner) || typeof owner.display !== "string") return null;
  return { kind: text(owner.kind), display: owner.display };
}

function parseEnvironment(env) {
  if (!isRecord(env) || typeof env.name !== "string") return null;
  return {
    name: env.name,
    deployment: text(env.deployment),
    source: text(env.source),
    status: text(env.status) ?? "none",
    observeProjectId: text(env.observeProjectId),
  };
}

function parseActivity(activity) {
  if (!isRecord(activity)) return null;
  return {
    lastRunAt: text(activity.lastRunAt),
    runs24h: number(activity.runs24h) ?? 0,
    failed24h: number(activity.failed24h) ?? 0,
    costUsd24h: number(activity.costUsd24h),
  };
}

/** A StudioAgentListItem from Studio's answer, or null when it is not one. */
export function parseStudioAgentListItem(value, isAgentId) {
  if (!isRecord(value) || !isAgentId(value.id)) return null;
  if (typeof value.name !== "string") return null;
  const environments = Array.isArray(value.environments)
    ? value.environments.map(parseEnvironment).filter(Boolean)
    : [];
  return {
    id: value.id,
    name: value.name,
    owner: parseOwner(value.owner),
    type: text(value.type) ?? "other",
    project: text(value.project) ?? "",
    environments,
    createdAt: text(value.createdAt),
    updatedAt: text(value.updatedAt),
    activity: parseActivity(value.activity),
  };
}
