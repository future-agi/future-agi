import { createContext, useCallback, useEffect, useRef, useState } from "react";

/**
 * The provider's page (GitHub's install page, Slack's consent page) opens in
 * a window drawn over Future AGI (ConnectWindowFrame) and reports back, standing
 * in for the redirect to our setup / callback URL. It used to be a real popup,
 * but browsers that turn popups into tabs broke the flow (Vel, 3 Dec).
 */
const MSG = "fagi-proto-connect";

export const CONNECT_PATHS = {
  github: "/proto/github-install",
  slack: "/proto/slack-authorize",
};

/** Set while a provider page renders inside Future AGI: { search }. */
export const ConnectWindowContext = createContext(null);

let inPageReply = null;
/** ConnectWindowFrame registers where an in-page provider page replies. */
export const setInPageReply = (fn) => {
  inPageReply = fn;
};

/** In the provider page: tell Future AGI what happened. */
export const replyToOpener = (payload) => {
  if (inPageReply) {
    inPageReply({ type: MSG, ...payload });
    return true;
  }
  /* Opened as a real popup (e.g. the /proto route opened by hand). */
  if (!window.opener) return false;
  window.opener.postMessage({ type: MSG, ...payload }, window.location.origin);
  setTimeout(() => window.close(), 60);
  return true;
};

/**
 * In Future AGI: open the provider page and hear back from it. Render
 * <ConnectWindowFrame win={win} /> next to the caller. `onResult` gets the
 * page's message, or { outcome: "closed" } when the person closes the window
 * without finishing (no redirect ever comes).
 */
export function useConnectWindow(onResult) {
  const settled = useRef(false);
  /* Several screens mount this; only the one that opened the window listens. */
  const mine = useRef(false);
  const handler = useRef(onResult);
  handler.current = onResult;
  const [status, setStatus] = useState("idle"); // idle | open
  const [url, setUrl] = useState(null);

  const deliver = useCallback((data) => {
    if (data?.type !== MSG || !mine.current) return;
    mine.current = false;
    settled.current = true;
    setStatus("idle");
    setUrl(null);
    handler.current(data);
  }, []);

  /* A real popup's postMessage, if the page was ever opened that way. */
  useEffect(() => {
    const onMessage = (e) => {
      if (e.origin === window.location.origin) deliver(e.data);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [deliver]);

  const open = useCallback((next) => {
    settled.current = false;
    mine.current = true;
    setUrl(next);
    setStatus("open");
  }, []);
  /* The person closed the window without finishing. */
  const dismiss = useCallback(() => {
    setUrl(null);
    setStatus("idle");
    if (settled.current) return;
    mine.current = false;
    handler.current({ outcome: "closed" });
  }, []);
  const focus = useCallback(() => {}, []);
  const close = useCallback(() => {
    settled.current = true; // closing it ourselves isn't the person cancelling on the provider
    mine.current = false;
    setUrl(null);
    setStatus("idle");
  }, []);

  return { open, focus, close, status, url, deliver, dismiss };
}
