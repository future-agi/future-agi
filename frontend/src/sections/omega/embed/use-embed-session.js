// React glue for one framed surface: runs the omega-embed/1 bridge, keeps the
// parent URL and the child route in step, passes the theme down, and tracks
// the gate the user sees (connecting, checking, connected, needs-key, refused,
// timeout; the steps are in gate-status.js).
//
// With `requireDoc` (the EE Console) the child names its document in
// every hello and gate, and the frame's load event goes to the bridge
// (onFrameLoad). When the bridge reports a new document, the old document's
// status ends: the surface goes back to connecting, its bounds start over and,
// after a reload, so does the wait for a hello. Nothing here ever sees a doc.
import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { createEmbedBridge } from "./bridge";
import {
  DIAGNOSIS,
  HELLO_TIMEOUT_MS,
  LOAD_AGAIN,
  STILL_LOADING,
  diagnoseMissingHello,
} from "./diagnosis";
import { EMBED_STATUS, GATE_EVENT, nextEmbedStatus } from "./gate-status";
import { childPathFromParent, parentPathFromChild } from "./route-sync";

export { EMBED_STATUS };

// How long the child may take to report its gate when its word decides:
// - after a hello we hold no key for. A repeat hello from the SAME document
//   can race with a key just handed over. A reloaded Studio document has lost
//   its memory-only key and reports "needs-key"; neither side restores it
//   from storage. Only a freshly opened/pasted link can hand over a key again;
// - with `requireGate` (Studio, the EE Console), after a key was handed over
//   and is being checked.
// This bound only matters for a child that never reports a gate; it sits well
// above Studio's 3 s wait for a key. When it passes, the surface asks for a key
// again (needs-key); it never turns connected on its own.
//
// A surface may set `noKeyTimeoutMs` to 0 (the Console: a hello it could not
// answer means its own mint failed, so it already knows why). That says
// nothing about a key it did hand over: the child needs a round trip before it
// can report on it, so such a key gets this whole bound instead.
//
// The bound for a key runs from the first key handed over in an attempt. The
// Console is handed a fresh key for every hello, so a repeat hello must not
// push it out, and once it has passed a further key changes nothing: the
// surface keeps asking for a key until the child reports its gate or the
// user reconnects (retry).
export const NO_KEY_GATE_TIMEOUT_MS = 8000;

//
// A child that asks its own server again after a failed answer (the Console)
// needs longer than that; its surface names the bound with `keyCheckTimeoutMs`.
const keyCheckBound = ({ keyCheckTimeoutMs, noKeyTimeoutMs }) => {
  if (keyCheckTimeoutMs > 0) return keyCheckTimeoutMs;
  return noKeyTimeoutMs > 0 ? noKeyTimeoutMs : NO_KEY_GATE_TIMEOUT_MS;
};

// While a surface says that nothing is there, how often its `explainNoHello` is
// asked whether that has changed.
export const RETURN_CHECK_MS = 15000;

// A frame may load itself once more (LOAD_AGAIN), and again only after its page
// has been connected for this long. A hello is not enough: a page that says
// hello and then breaks would be loaded without end.
export const LOADED_WELL_MS = 60000;

const WAITING = new Set([
  EMBED_STATUS.connecting,
  EMBED_STATUS.checking,
  EMBED_STATUS.diagnosing,
]);

export function useEmbedSession({
  frameRef,
  frameSrc,
  expectedOrigin,
  getToken,
  getTokens,
  getModels,
  onReauth,
  basePath,
  themeMode,
  productAvailability,
  probePath,
  onOpen,
  onStatusChange,
  onTelemetry,
  onBadge,
  helloTimeoutMs = HELLO_TIMEOUT_MS,
  noKeyTimeoutMs = NO_KEY_GATE_TIMEOUT_MS,
  keyCheckTimeoutMs,
  explainNoHello,
  slowAfterMs,
  requireGate = false,
  requireDoc = false,
}) {
  const location = useLocation();
  const navigate = useNavigate();
  const [status, setStatus] = useState(EMBED_STATUS.connecting);
  const [diagnosis, setDiagnosis] = useState(null);
  const [attempt, setAttempt] = useState(0);
  // The person has been waiting for longer than slowAfterMs.
  const [slow, setSlow] = useState(false);
  // The frame was loaded once more by itself (LOAD_AGAIN; see LOADED_WELL_MS).
  const loadedAgain = useRef(false);
  const startOver = useRef(() => {});
  // How often the person has started over.
  const [retries, setRetries] = useState(0);

  const bridgeRef = useRef(null);
  const helloSeen = useRef(false);
  const noKeyTimer = useRef(null);
  // The running bound waits on a key handed over (not on a hello we held no
  // key for).
  const checkingKey = useRef(false);
  // This attempt's bound for a key passed with no word from the child.
  const keyCheckLapsed = useRef(false);
  // A key was handed to the current document.
  const keyHanded = useRef(false);
  // The child has said that it gave up on a key it was handed. For one that
  // asks again by itself (keyCheckTimeoutMs), a further key does not bring the
  // long "checking" back: Reconnect stays until the child says "ready". A
  // child that says "needs-key" before it was handed any has not given up: the
  // first key it gets still opens it.
  const childGaveUp = useRef(false);
  // Cancels the running wait for a hello.
  const stopHelloWait = useRef(() => {});
  // The frame element fired a load event (so a bridge started later knows).
  const frameLoaded = useRef(false);
  const lastChildPath = useRef(
    basePath
      ? childPathFromParent(location.pathname, location.search, basePath)
      : "/",
  );
  // The bridge answers embed.reauth only when there is a prompt for it.
  const reauthEnabled = typeof onReauth === "function";
  const latest = useRef({});
  latest.current = {
    getToken,
    getTokens,
    getModels,
    onReauth,
    onTelemetry,
    onBadge,
    onOpen,
    onStatusChange,
    location,
    navigate,
    basePath,
    noKeyTimeoutMs,
    keyCheckTimeoutMs,
    explainNoHello,
    requireGate,
    frameSrc,
    probePath,
    helloTimeoutMs,
  };

  // Ends the wait: the child reported its gate, the user reconnects, or the
  // bridge goes away.
  const clearNoKeyTimer = useCallback(() => {
    clearTimeout(noKeyTimer.current);
    noKeyTimer.current = null;
    checkingKey.current = false;
    keyCheckLapsed.current = false;
  }, []);

  const step = useCallback((event) => {
    const { requireGate: gated } = latest.current;
    setStatus((current) =>
      nextEmbedStatus(current, event, { requireGate: gated }),
    );
  }, []);

  // The bound on the child's word (NO_KEY_GATE_TIMEOUT_MS). A key handed over
  // (`forKey`) gets the whole bound once: it replaces a bound still waiting on
  // a hello we held no key for, never a bound already running for a key.
  const awaitVerdict = useCallback(
    ({ forKey = false } = {}) => {
      if (noKeyTimer.current && (!forKey || checkingKey.current)) return;
      clearTimeout(noKeyTimer.current);
      checkingKey.current = forKey;
      const { noKeyTimeoutMs: bound } = latest.current;
      noKeyTimer.current = setTimeout(
        () => {
          noKeyTimer.current = null;
          if (checkingKey.current) keyCheckLapsed.current = true;
          checkingKey.current = false;
          step({ kind: GATE_EVENT.noVerdict });
        },
        forKey ? keyCheckBound(latest.current) : bound,
      );
    },
    [step],
  );

  const cancelHelloWait = useCallback(() => {
    stopHelloWait.current();
    stopHelloWait.current = () => {};
  }, []);

  // Waits helloTimeoutMs for a hello. None: find out why, then show the cause.
  // A surface's own `explainNoHello` is asked first: it can say that the page is
  // still loading (the wait goes on, and it is asked again after the same
  // time), have the frame loaded once more, name the cause, or leave it to the
  // shared diagnosis.
  const waitForHello = useCallback(() => {
    cancelHelloWait();
    helloSeen.current = false;
    let cancelled = false;
    const {
      frameSrc: src,
      probePath: probe,
      helloTimeoutMs: timeoutMs,
    } = latest.current;
    const startedAt = Date.now();
    const over = () => cancelled || helloSeen.current;
    const look = async () => {
      if (over()) return;
      const cause = await latest.current.explainNoHello?.({
        src,
        loaded: frameLoaded.current,
        waitedMs: Date.now() - startedAt,
        frame: frameRef.current,
        loadedAgain: loadedAgain.current,
      });
      if (over()) return;
      if (cause === STILL_LOADING) {
        timer = setTimeout(look, timeoutMs);
        return;
      }
      if (cause === LOAD_AGAIN && !loadedAgain.current) {
        loadedAgain.current = true;
        startOver.current();
        return;
      }
      const named = cause && cause !== LOAD_AGAIN;
      if (!named) setStatus(EMBED_STATUS.diagnosing);
      const result = named
        ? { cause }
        : await diagnoseMissingHello({ src, probePath: probe });
      if (over()) return;
      setDiagnosis(result);
      setStatus(EMBED_STATUS.timeout);
    };
    let timer = setTimeout(look, timeoutMs);
    stopHelloWait.current = () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [cancelHelloWait, frameRef]);

  // The bridge lives as long as the frame's origin does.
  useEffect(() => {
    const bridge = createEmbedBridge({
      expectedOrigin,
      requireDoc,
      getFrameWindow: () => frameRef.current?.contentWindow ?? null,
      getToken: (context) =>
        (context
          ? latest.current.getToken?.(context)
          : latest.current.getToken?.()) ?? null,
      // Forward the document's cancellation context all the way to a stateful
      // minter. Discarding only its returned keys is too late for its cache.
      getTokens: (want, context) => {
        if (latest.current.getTokens) {
          return context
            ? latest.current.getTokens(want, context)
            : latest.current.getTokens(want);
        }
        const token = context
          ? latest.current.getToken?.(context)
          : latest.current.getToken?.();
        return Promise.resolve(token ?? null).then((value) =>
          value ? [value] : [],
        );
      },
      // The model list for the frame's current document, read when the frame
      // asks (requireDoc only); no loader means no list.
      getModels: (context) => latest.current.getModels?.(context) ?? null,
      // The step-up prompt for embed.reauth (requireDoc only).
      onReauth: reauthEnabled
        ? (context) => latest.current.onReauth(context)
        : undefined,
      onEvent: (event) => {
        const { location: loc, navigate: nav, basePath: base } = latest.current;
        switch (event.kind) {
          case "hello":
            helloSeen.current = true;
            break;
          case GATE_EVENT.document:
            // A new document (requireDoc): what the old one was handed or
            // proved ends, and so do the bounds that waited on it.
            clearNoKeyTimer();
            keyHanded.current = false;
            childGaveUp.current = false;
            setDiagnosis(null);
            step(event);
            // Load waits for a live proof/new hello; an early replacement
            // hello also starts a fresh bound rather than inheriting A's wait.
            waitForHello();
            break;
          case GATE_EVENT.keySent:
            keyHanded.current = true;
            if (latest.current.requireGate) {
              // Its bound already passed unanswered: another key is the same
              // unconfirmed attempt and must not bring "checking" back.
              if (keyCheckLapsed.current) break;
              if (childGaveUp.current && latest.current.keyCheckTimeoutMs > 0)
                break;
              step(event);
              // Only the child's gate can say the key works.
              awaitVerdict({ forKey: true });
              break;
            }
            step(event);
            break;
          case GATE_EVENT.noKey:
            step(event);
            setDiagnosis(null);
            awaitVerdict();
            break;
          case GATE_EVENT.gate:
            clearNoKeyTimer();
            childGaveUp.current =
              event.state === "needs-key" && keyHanded.current;
            step(event);
            break;
          case "route": {
            if (!base) break;
            lastChildPath.current = event.path;
            const target = parentPathFromChild(base, event.path);
            if (target !== `${loc.pathname}${loc.search}`) {
              // The child's first report after a hello only corrects the URL;
              // a push there would make Back bounce straight forward again.
              nav(target, { replace: event.first });
            }
            break;
          }
          case "open":
            if (latest.current.onOpen) latest.current.onOpen(event.url);
            else
              nav(`${event.url.pathname}${event.url.search}${event.url.hash}`);
            break;
          case "telemetry":
            latest.current.onTelemetry?.(event.message);
            break;
          case "badge":
            latest.current.onBadge?.(event.inbox);
            break;
          case "reauth":
            // Telemetry carries the state only: no doc, request or token.
            latest.current.onTelemetry?.({
              kind: "reauth",
              state: event.state,
            });
            break;
          default:
            break;
        }
      },
    });
    bridgeRef.current = bridge;
    // The frame already loaded a document that this bridge did not see.
    if (frameLoaded.current) bridge.documentLoaded();
    return () => {
      bridge.dispose();
      bridgeRef.current = null;
      clearNoKeyTimer();
    };
  }, [
    expectedOrigin,
    requireDoc,
    reauthEnabled,
    frameRef,
    clearNoKeyTimer,
    step,
    awaitVerdict,
    waitForHello,
  ]);

  // No hello within the timeout: find out why, then show the cause.
  useEffect(() => {
    waitForHello();
    return cancelHelloWait;
  }, [
    attempt,
    frameSrc,
    probePath,
    helloTimeoutMs,
    waitForHello,
    cancelHelloWait,
  ]);

  // Every load suspends readiness; the bridge probes a pre-load candidate.
  // Never infer document identity from hello/load arrival order.
  const onFrameLoad = useCallback(() => {
    frameLoaded.current = true;
    bridgeRef.current?.documentLoaded();
  }, []);

  // Parent URL -> child route (Back/Forward, links elsewhere in the app).
  useEffect(() => {
    if (!basePath) return;
    const childPath = childPathFromParent(
      location.pathname,
      location.search,
      basePath,
    );
    if (childPath === lastChildPath.current) return;
    lastChildPath.current = childPath;
    bridgeRef.current?.navigate(childPath);
  }, [basePath, location.pathname, location.search]);

  useEffect(() => {
    bridgeRef.current?.setTheme(themeMode);
  }, [themeMode, expectedOrigin]);

  useEffect(() => {
    if (productAvailability !== undefined) {
      bridgeRef.current?.setProductAvailability(productAvailability);
    }
  }, [productAvailability, expectedOrigin, requireDoc, frameRef]);

  useEffect(() => {
    latest.current.onStatusChange?.(status, diagnosis);
  }, [status, diagnosis]);

  // One wait from the frame's start to an answer, whatever step it is in, and
  // also while the frame loads itself once more.
  const waiting = WAITING.has(status);
  useEffect(() => {
    setSlow(false);
    if (!waiting || !slowAfterMs) return undefined;
    const timer = setTimeout(() => setSlow(true), slowAfterMs);
    return () => clearTimeout(timer);
  }, [retries, waiting, slowAfterMs]);

  const connected = status === EMBED_STATUS.connected;
  useEffect(() => {
    if (!connected) return undefined;
    const timer = setTimeout(() => {
      loadedAgain.current = false;
    }, LOADED_WELL_MS);
    return () => clearTimeout(timer);
  }, [connected, attempt]);

  // Reloads the frame and starts a fresh handshake and timer.
  const reload = useCallback(() => {
    clearNoKeyTimer();
    keyHanded.current = false;
    childGaveUp.current = false;
    // A new frame element: its document has not loaded yet.
    frameLoaded.current = false;
    const bridge = bridgeRef.current;
    if (bridge) {
      bridge.reset();
      // The reloaded frame starts at its first route; send the current one
      // as soon as it says hello.
      if (latest.current.basePath) bridge.navigate(lastChildPath.current);
    }
    setDiagnosis(null);
    setStatus(EMBED_STATUS.connecting);
    setAttempt((n) => n + 1);
  }, [clearNoKeyTimer]);
  startOver.current = reload;
  // The person's own retry: the frame may load itself once more again.
  const retry = useCallback(() => {
    loadedAgain.current = false;
    setRetries((n) => n + 1);
    reload();
  }, [reload]);

  // Nothing was there, and the surface says so. A surface that can tell
  // (`explainNoHello`) is asked now and then, and as soon as the browser is
  // online again; once the page is there, the frame is loaded by itself. Not
  // where the page was there all along: another load changes nothing then.
  const gone =
    status === EMBED_STATUS.timeout && diagnosis?.cause !== DIAGNOSIS.tooSlow;
  useEffect(() => {
    if (!gone || loadedAgain.current || !latest.current.explainNoHello)
      return undefined;
    let over = false;
    const look = async () => {
      const cause = await latest.current.explainNoHello({
        src: latest.current.frameSrc,
        loaded: true,
        waitedMs: 0,
        frame: null,
        loadedAgain: false,
      });
      if (over || cause !== LOAD_AGAIN) return;
      loadedAgain.current = true;
      reload();
    };
    const timer = setInterval(look, RETURN_CHECK_MS);
    window.addEventListener("online", look);
    return () => {
      over = true;
      clearInterval(timer);
      window.removeEventListener("online", look);
    };
  }, [gone, reload]);

  return { status, diagnosis, attempt, slow, retry, onFrameLoad };
}
