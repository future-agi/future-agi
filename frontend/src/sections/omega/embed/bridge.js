// The parent side of omega-embed/1, without React.
//
// It listens on the host window for messages from one frame. A message counts
// only when event.source is that frame's window AND event.origin is the
// frame's expected origin. The handshake:
//   child  -> parent  embed.hello {protocol, doc?, want?}
//   parent -> child   embed.key {token, doc?, left?}   (targetOrigin = expected origin)
// A hello with `want` (CP P7, 2-8) is answered with up to `want` keys from one
// mint, sent back to back, each saying how many are still `left`. The keys
// come from getTokens(want) (or getToken() for one) at that moment and are not
// kept afterwards; a mint that fails sends nothing. Every later message
// (route, open, gate, telemetry, badge) is ignored until a hello arrives.
//
// The frame's document. A child may name its document in every
// hello and gate (`doc`, a nonce drawn once per document load); every key that
// answers such a hello echoes its doc. With `requireDoc` (the EE Console):
// - a hello or gate that names no document is ignored;
// - the doc of the hello Future AGI answers is the frame's current document,
//   and a gate counts only when it names that doc;
// - a previously unseen hello immediately ends its predecessor, aborts its
//   mint BEFORE reporting `document`, and is answered without waiting for load;
// - load never proves which document sent an earlier hello: that document may
//   have been aborted. Every load suspends readiness and cancels its mint, but
//   keeps the candidate nonce (not a load credit, and not yet retired);
// - only a fresh, one-use host probe's proof can resume that same candidate.
//   A different, non-retired hello replaces it immediately. Ordinary queued
//   hellos/gates cannot restore a suspended candidate's readiness;
// - retired identities are retained for the bridge's lifetime. Stateful
//   minters must ignore aborted results, not just outgoing keys;
// - every mint also carries the document's identity: an opaque object, new
//   for each document and kept across a load and the proof that resumes the
//   same document. A minter may keep its answer about the viewer per
//   document with it. It is never the nonce and carries nothing.
// Safe pre-load auth AND post-load liveness require a probe-aware child. The
// older EE child ignores probes: after a load following hello it stays closed,
// rather than inheriting readiness. Arrival-order inference cannot fix that.
// No event the bridge reports carries a doc.
//
// The model list (requireDoc only, when getModels is given). The child asks
// with embed.models.request {doc, requestId, model?}; it is answered only when it comes
// from this frame's window and origin, names the current admitted document,
// and that document's session is open. Every request reads the list afresh
// (with `model`, getModels also mints an authorization for that model) and
// the answer goes back as embed.models {doc, ...} to the frame's exact
// origin, only if that document is still the current one. Nothing is sent
// without a request. A load, a replacement document, reset or disposal aborts
// the read. Nothing about the list or its authorization is reported in any
// event or kept after it is posted.
//
// The step-up request (requireDoc and onReauth only). The child asks with
// embed.reauth {protocol, doc, request, reason}; it is read only from this
// frame's window and origin, naming the current document, once the session is
// open. One request per document at a time (a second is ignored); an unknown
// reason is answered "failed" at once; onReauth({reason, signal}) must settle
// {state: "done"|"cancelled"|"failed", token?} within 300 s or the answer is
// "failed"; after "cancelled", requests for that document get "failed" for
// 30 s without asking onReauth. The answer is embed.reauthed {doc, request,
// state, token?} to the frame's exact origin, only if that document is still
// current. A load, a replacement document, reset or disposal aborts the
// request and sends nothing. The token is never kept or reported; the only
// event is {kind: "reauth", state}.
import {
  EMBED_ADDED_MESSAGE,
  REAUTH_REASONS,
  keysWanted,
  reauthedMessageOf,
} from "./additions";
import {
  EMBED_MODELS_REQUEST_MESSAGE,
  modelsMessage,
  readModelsRequest,
} from "./host-models";
import {
  EMBED_DOCUMENT_MESSAGE,
  EMBED_MESSAGE,
  documentProbeMessage,
  keyMessage,
  navigateMessage,
  normalizeEmbedPath,
  parseChildMessage,
  sameOriginUrl,
  themeMessage,
} from "./protocol";

// The host answers a step-up request within this bound (the Console waits 330 s).
export const REAUTH_ANSWER_MS = 300_000;
// After a cancelled answer, a new request for that doc gets "failed" unprompted.
export const REAUTH_QUIET_MS = 30_000;

const PRODUCT_AVAILABILITY = new Set([
  "admitted",
  "paused",
  "withheld",
  "unknown",
]);

const isEmbedShaped = (data) =>
  data !== null &&
  typeof data === "object" &&
  typeof data.type === "string" &&
  data.type.startsWith("embed.");

/**
 * @param {object} options
 * @param {() => (Window|null)} options.getFrameWindow  the frame's contentWindow
 * @param {string} options.expectedOrigin  the only origin the frame may speak from
 * @param {(context?: {signal: AbortSignal}) => (string|null|Promise<string|null>)} [options.getToken]  one key
 * @param {(want: number, context?: {signal: AbortSignal, document: object}) => (string[]|Promise<string[]>)} [options.getTokens]
 *   up to `want` keys from one mint; preferred over getToken when given.
 *   With requireDoc, context.signal aborts when that document ends or loads. A
 *   stateful minter must check it before applying either a successful or
 *   failed result. context.document is the document's opaque identity, the
 *   same across a load and its proof.
 * @param {(context: {signal: AbortSignal, document: object, model?: string}) => (object|null|Promise<object|null>)} [options.getModels]
 *   (requireDoc) the model list for the current document, read on each
 *   embed.models.request: {models, attestation, runAuthorization?} or null
 *   for none. `model` is the request's picked model, when it names one. The
 *   signal aborts when that document ends or loads.
 * @param {(context: {reason: string, signal: AbortSignal}) => Promise<{state: string, token?: string}>} [options.onReauth]
 *   (requireDoc) the step-up prompt, see "The step-up request" above.
 * @param {(event: object) => void} [options.onEvent]
 *   receives {kind: 'hello'|'key-sent'|'no-key'|'route'|'open'|'gate'|
 *   'telemetry'|'badge'|'document'|'rejected', ...}
 * @param {Window} [options.hostWindow]
 * @param {boolean} [options.requireDoc]  the child names its document
 */
export function createEmbedBridge({
  getFrameWindow,
  expectedOrigin,
  getToken,
  getTokens,
  getModels,
  onReauth,
  onEvent = () => {},
  hostWindow = window,
  requireDoc = false,
}) {
  if (!expectedOrigin || expectedOrigin === "null") {
    throw new Error("omega-embed: an expected origin is required");
  }

  let disposed = false;
  let open = false; // a hello has been accepted from the current frame
  let minting = null; // the hello whose keys are being minted: {doc}
  let theme = null;
  let productAvailability = null; // unset for surfaces outside the Console
  let sentProductAvailability = null;
  let pendingPath = null;
  let routesSinceHello = 0;

  // A WindowProxy/load does not identify its document. Do not infer ownership
  // from hello order or keep an unclaimed load as admission credit.
  let currentDoc = null;
  let suspended = false;
  let loadChallenge = null;
  // A live proof survives a retryable mint failure. Its gate stays updateable
  // until a successful remint, and never survives another load or retirement.
  let revalidation = null;
  let documentMint = null;
  // The current document's identity for the minter: new per document, kept
  // across a load and its proof, never the nonce.
  let documentIdentity = null;
  // Never evict: nonce randomness prevents collisions, not observed replays.
  const retiredDocs = new Set();

  const emit = (event) => {
    if (!disposed) onEvent(event);
  };

  const post = (message) => {
    const frameWindow = getFrameWindow();
    if (!frameWindow) return false;
    frameWindow.postMessage(message, expectedOrigin);
    return true;
  };

  const flushProductAvailability = () => {
    if (
      disposed ||
      !open ||
      productAvailability === null ||
      productAvailability === sentProductAvailability
    ) {
      return;
    }
    // Display state only: no identity, key, document nonce or extra fields.
    if (
      post({
        type: "product.availability",
        version: 1,
        products: { sandboxes: productAvailability },
      })
    ) {
      sentProductAvailability = productAvailability;
    }
  };

  const flushAfterHello = () => {
    if (theme) post(themeMessage(theme));
    if (pendingPath) {
      post(navigateMessage(pendingPath));
      pendingPath = null;
    }
    flushProductAvailability();
  };

  // The one outstanding step-up request: {doc, controller, timer, done}.
  let reauthRun = null;
  // After a cancelled answer: {doc, timer}.
  let reauthQuiet = null;

  // Ends the outstanding request without an answer.
  const abortReauth = () => {
    if (!reauthRun) return;
    clearTimeout(reauthRun.timer);
    reauthRun.done = true;
    reauthRun.controller.abort();
    reauthRun = null;
  };

  const clearReauthQuiet = () => {
    if (reauthQuiet) clearTimeout(reauthQuiet.timer);
    reauthQuiet = null;
  };

  const cancelDocumentMint = () => {
    abortReauth();
    documentMint?.abort();
    documentMint = null;
    minting = null;
    revalidation = null;
    open = false;
    sentProductAvailability = null;
    routesSinceHello = 0;
  };

  // A new identity or frame element really retires the old doc. A bare load
  // cannot: it might be this candidate completing its own slow load.
  const forgetDocument = () => {
    cancelDocumentMint();
    if (currentDoc !== null) retiredDocs.add(currentDoc);
    currentDoc = null;
    documentIdentity = null;
    suspended = false;
    loadChallenge = null;
  };

  const admitHello = (doc, proved = false) => {
    if (!doc || retiredDocs.has(doc)) return false;
    if (doc === currentDoc) {
      if (suspended && !proved) return false;
      if (proved) {
        suspended = false;
        loadChallenge = null;
        documentMint = new AbortController();
      }
      return true;
    }
    forgetDocument(); // cancellation precedes the readiness reset below
    currentDoc = doc;
    documentIdentity = Object.freeze({});
    documentMint = new AbortController();
    emit({ kind: "document", cause: "hello" });
    return true;
  };

  const newLoadChallenge = () => {
    try {
      const bytes = hostWindow.crypto.getRandomValues(new Uint8Array(16));
      return hostWindow
        .btoa(String.fromCharCode(...bytes))
        .replace(/\+/g, "-")
        .replace(/\//g, "_")
        .replace(/=+$/, "");
    } catch {
      // No weak fallback: without fresh entropy the candidate stays suspended.
      return null;
    }
  };

  function answerReauth(frameWindow, request, state, token) {
    const message =
      reauthedMessageOf(request.doc, request.request, state, token) ??
      reauthedMessageOf(request.doc, request.request, "failed");
    frameWindow.postMessage(message, expectedOrigin);
    emit({ kind: "reauth", state: message.state });
  }

  // Starts (or refuses) one step-up request that passed the frame, origin,
  // doc and shape checks.
  function startReauth(frameWindow, request) {
    if (!onReauth || !requireDoc || disposed || !open) return;
    if (currentDoc === null || request.doc !== currentDoc) return;
    if (reauthRun && reauthRun.doc === request.doc) return;
    if (!REAUTH_REASONS.includes(request.reason)) {
      answerReauth(frameWindow, request, "failed");
      return;
    }
    if (reauthQuiet && reauthQuiet.doc === request.doc) {
      answerReauth(frameWindow, request, "failed");
      return;
    }
    const run = {
      doc: request.doc,
      controller: new AbortController(),
      timer: null,
      done: false,
    };
    reauthRun = run;
    const finish = (state, token) => {
      if (run.done) return;
      const gone =
        disposed ||
        !open ||
        run.doc !== currentDoc ||
        getFrameWindow() !== frameWindow;
      clearTimeout(run.timer);
      run.done = true;
      if (reauthRun === run) reauthRun = null;
      run.controller.abort();
      if (gone) return;
      if (state === "cancelled") {
        clearReauthQuiet();
        reauthQuiet = {
          doc: run.doc,
          timer: setTimeout(() => {
            reauthQuiet = null;
          }, REAUTH_QUIET_MS),
        };
      }
      answerReauth(frameWindow, request, state, token);
    };
    run.timer = setTimeout(() => finish("failed"), REAUTH_ANSWER_MS);
    Promise.resolve()
      .then(() =>
        onReauth({ reason: request.reason, signal: run.controller.signal }),
      )
      .then(
        (result) => finish(result?.state, result?.token),
        () => finish("failed"),
      );
  }

  const ignoreForDoc = (type) =>
    emit({ kind: "rejected", reason: "doc", type });

  // Answers one embed.models.request from the frame's window and origin: only
  // for the current document's open session, and only if that document is
  // still the current one when the list arrives.
  async function answerModelsRequest(frameWindow, request) {
    if (!getModels || !requireDoc || disposed || !open || !documentMint) {
      return;
    }
    if (!request || currentDoc === null || request.doc !== currentDoc) return;
    const { doc, model, requestId } = request;
    const { signal } = documentMint;
    const context = { signal, document: documentIdentity };
    if (model !== undefined) context.model = model;
    let answer = null;
    try {
      answer = await getModels(context);
    } catch {
      answer = null;
    }
    const gone =
      disposed ||
      signal.aborted ||
      !open ||
      doc !== currentDoc ||
      getFrameWindow() !== frameWindow;
    if (gone || !answer || !Array.isArray(answer.models)) return;
    // Every answer echoes its request's id; an authorization answers only a
    // request that names its model.
    frameWindow.postMessage(
      modelsMessage({
        doc,
        requestId,
        models: answer.models,
        attestation: answer.attestation,
        runAuthorization:
          model === undefined ? undefined : answer.runAuthorization,
      }),
      expectedOrigin,
    );
  }

  // Up to `want` usable keys; anything that is not a non-empty string is
  // dropped, and a failed mint is no keys at all.
  async function mintKeys(want, context) {
    try {
      if (getTokens) {
        const tokens = await (context
          ? getTokens(want, context)
          : getTokens(want));
        return Array.isArray(tokens)
          ? tokens
              .filter((t) => typeof t === "string" && t.length > 0)
              .slice(0, want)
          : [];
      }
      const token = getToken
        ? await (context ? getToken(context) : getToken())
        : null;
      return typeof token === "string" && token.length > 0 ? [token] : [];
    } catch {
      return [];
    }
  }

  // A hello while this document's mint is in flight is dropped. A load or
  // replacement hello cancels its context. A proof may carry the living
  // child's current gate: ready waits for a successful remint, including a
  // later refill after failure. Newer gates update the retained verdict.
  async function handshake(frameWindow, want, doc) {
    if (minting && minting.doc === doc) return;
    const context = requireDoc
      ? { signal: documentMint.signal, document: documentIdentity }
      : undefined;
    const attempt = { doc, context, revalidation };
    minting = attempt;
    let tokens;
    try {
      tokens = await mintKeys(want, context);
    } finally {
      if (minting === attempt) minting = null;
    }
    // The frame may have navigated or unmounted while the keys were minted,
    // or (requireDoc) loaded another document in the same window.
    const gone =
      disposed ||
      getFrameWindow() !== frameWindow ||
      (requireDoc && (context.signal.aborted || doc !== currentDoc));
    if (gone) {
      tokens.length = 0;
      return;
    }
    open = true;
    routesSinceHello = 0;
    const count = tokens.length;
    if (count > 0) {
      // Back to back, so the child reads one answer: `left` counts down to
      // the last key, which carries none. Each echoes the hello's doc.
      tokens.forEach((token, index) => {
        frameWindow.postMessage(
          keyMessage(token, count - 1 - index, doc),
          expectedOrigin,
        );
      });
      tokens.length = 0;
      emit({ kind: "key-sent", count, want });
    } else {
      emit({ kind: "no-key", want });
    }
    const provedGate = attempt.revalidation?.gate;
    if (count > 0) revalidation = null;
    if (provedGate && (count > 0 || provedGate !== "ready")) {
      emit({ kind: "gate", state: provedGate });
    }
    flushAfterHello();
  }

  function handleMessage(event) {
    if (disposed) return;
    const frameWindow = getFrameWindow();
    const fromFrame = Boolean(frameWindow) && event.source === frameWindow;
    if (!fromFrame || event.origin !== expectedOrigin) {
      if (isEmbedShaped(event.data)) {
        emit({
          kind: "rejected",
          reason: fromFrame ? "origin" : "source",
          origin: event.origin,
          type: event.data.type,
        });
      }
      return;
    }
    if (event.data?.type === EMBED_MODELS_REQUEST_MESSAGE) {
      answerModelsRequest(frameWindow, readModelsRequest(event.data));
      return;
    }
    const message = parseChildMessage(event.data);
    if (!message) return;

    if (message.type === EMBED_DOCUMENT_MESSAGE.proof) {
      if (!requireDoc) return;
      if (
        !suspended ||
        !loadChallenge ||
        message.challenge !== loadChallenge ||
        !admitHello(message.doc, true)
      ) {
        ignoreForDoc(message.type);
        return;
      }
      revalidation = { gate: message.state };
      emit({ kind: "hello", build: message.build ?? null });
      handshake(frameWindow, keysWanted(message), message.doc);
      return;
    }
    if (message.type === EMBED_MESSAGE.hello) {
      if (requireDoc && !admitHello(message.doc)) {
        ignoreForDoc(message.type);
        return;
      }
      emit({ kind: "hello", build: message.build ?? null });
      handshake(frameWindow, keysWanted(message), message.doc);
      return;
    }
    // After a live proof, keep newer gates during AND between mint attempts.
    // In particular, a failed attempt must not turn a subsequent ready into
    // admission before a successful remint. Before proof, queued candidate
    // gates still change nothing because revalidation is absent and open=false.
    if (
      requireDoc &&
      message.type === EMBED_MESSAGE.gate &&
      message.doc === currentDoc &&
      revalidation
    ) {
      revalidation.gate = message.state;
      if (!open || message.state === "ready") return;
    }
    if (!open) return;

    switch (message.type) {
      case EMBED_MESSAGE.route:
        routesSinceHello += 1;
        emit({
          kind: "route",
          path: message.path,
          first: routesSinceHello === 1,
        });
        break;
      case EMBED_MESSAGE.open: {
        const url = sameOriginUrl(message.href, hostWindow.location.origin);
        emit(
          url
            ? { kind: "open", url }
            : { kind: "rejected", reason: "open", type: message.type },
        );
        break;
      }
      case EMBED_MESSAGE.gate:
        // requireDoc: only the current document's word counts.
        if (requireDoc && (!message.doc || message.doc !== currentDoc)) {
          ignoreForDoc(message.type);
          break;
        }
        emit({ kind: "gate", state: message.state });
        break;
      case EMBED_ADDED_MESSAGE.telemetry:
        emit({ kind: "telemetry", message });
        break;
      case EMBED_ADDED_MESSAGE.badge:
        emit({ kind: "badge", inbox: message.inbox });
        break;
      case EMBED_ADDED_MESSAGE.reauth:
        startReauth(frameWindow, message);
        break;
      default:
        break;
    }
  }

  hostWindow.addEventListener("message", handleMessage);

  return {
    // Parent route changed: tell the child (or hold it until the hello).
    navigate(path) {
      const clean = normalizeEmbedPath(path);
      if (!clean) return;
      if (open) post(navigateMessage(clean));
      else pendingPath = clean;
    },
    setTheme(mode) {
      theme = mode === "dark" ? "dark" : "light";
      if (open) post(themeMessage(theme));
    },
    // Hold the latest classifier value until the existing hello boundary.
    // Refills do not resend it; a new or revalidated session does.
    setProductAvailability(sandboxes) {
      if (disposed) return;
      productAvailability = PRODUCT_AVAILABILITY.has(sandboxes)
        ? sandboxes
        : "unknown";
      flushProductAvailability();
    },
    // Every load invalidates readiness and its pending mint. It neither
    // consumes an inferred load credit nor retires an ambiguous candidate.
    // Only a response to THIS load's fresh probe can resume that candidate.
    // Without requireDoc a load changes nothing (Studio compatibility).
    documentLoaded() {
      if (!requireDoc || disposed) return;
      cancelDocumentMint();
      suspended = currentDoc !== null;
      loadChallenge = suspended ? newLoadChallenge() : null;
      emit({ kind: "document", cause: "load" });
      if (loadChallenge) post(documentProbeMessage(loadChallenge));
    },
    // A replacement frame element retires its predecessor, with no load credit.
    reset() {
      forgetDocument();
    },
    isOpen: () => open,
    dispose() {
      disposed = true;
      forgetDocument();
      clearReauthQuiet();
      hostWindow.removeEventListener("message", handleMessage);
    },
  };
}
