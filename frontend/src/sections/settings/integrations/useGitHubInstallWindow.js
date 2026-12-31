import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { integrationKeys, useStartGitHubInstall } from "src/api/integrations";
import { getErrorMessage } from "./utils";

export const GITHUB_INSTALL_MESSAGE = "futureagi:github-install";
export const GITHUB_INSTALL_CHANNEL = "futureagi-github-install";
export const GITHUB_INSTALL_PENDING = "futureagi:github-install-pending";
export const GITHUB_INSTALL_WINDOW = "futureagi:github-install-window";
export const GITHUB_INSTALL_WINDOW_NAME = "futureagi-github-install";

const WINDOW_FEATURES = "popup,width=1020,height=760";
const PENDING_MS = 30 * 60 * 1000;
const CLOSED_POLL_MS = 700;

const channelSupported = () => typeof BroadcastChannel !== "undefined";

const readPending = () => {
  try {
    const pending = JSON.parse(
      window.localStorage.getItem(GITHUB_INSTALL_PENDING) || "null",
    );
    return pending && Date.now() - Number(pending.at) < PENDING_MS
      ? pending
      : null;
  } catch {
    return null;
  }
};

const writePending = (token) => {
  try {
    window.localStorage.setItem(
      GITHUB_INSTALL_PENDING,
      JSON.stringify({ token, at: Date.now() }),
    );
  } catch {
    return;
  }
};

const clearPending = (token) => {
  try {
    if (token && readPending()?.token === token) {
      window.localStorage.removeItem(GITHUB_INSTALL_PENDING);
    }
  } catch {
    return;
  }
};

const readWindowToken = () => {
  try {
    return window.sessionStorage.getItem(GITHUB_INSTALL_WINDOW) || "";
  } catch {
    return "";
  }
};

const writeWindowToken = (win, token) => {
  try {
    win.sessionStorage.setItem(GITHUB_INSTALL_WINDOW, token);
  } catch {
    return;
  }
};

const clearWindowToken = () => {
  try {
    window.sessionStorage.removeItem(GITHUB_INSTALL_WINDOW);
  } catch {
    return;
  }
};

const newToken = () =>
  window.crypto?.randomUUID?.() ||
  `${Date.now()}-${Math.random().toString(36).slice(2)}`;

export function reportInstallOutcome(result) {
  if (!channelSupported()) return false;
  const windowToken = readWindowToken();
  if (windowToken) clearWindowToken();
  const pending = windowToken ? readPending() : null;
  const channel = new BroadcastChannel(GITHUB_INSTALL_CHANNEL);
  if (pending && pending.token === windowToken) {
    clearPending(pending.token);
    channel.postMessage({
      type: GITHUB_INSTALL_MESSAGE,
      token: pending.token,
      ...result,
    });
    channel.close();
    window.close();
    return true;
  }
  channel.postMessage({
    type: GITHUB_INSTALL_MESSAGE,
    outcome: result.outcome,
  });
  channel.close();
  return false;
}

export default function useGitHubInstallWindow({ onFinished } = {}) {
  const queryClient = useQueryClient();
  const { mutate: startInstall } = useStartGitHubInstall();
  const [status, setStatus] = useState("idle");
  const [error, setError] = useState(null);
  const popup = useRef(null);
  const token = useRef(null);
  const onFinishedNow = useRef(onFinished);
  onFinishedNow.current = onFinished;

  const refresh = useCallback(
    () => queryClient.refetchQueries({ queryKey: integrationKeys.all }),
    [queryClient],
  );

  const fail = (message) => {
    clearPending(token.current);
    token.current = null;
    setError(message);
    setStatus("error");
  };

  const open = () => {
    const nextToken = newToken();
    const win = window.open(
      "",
      `${GITHUB_INSTALL_WINDOW_NAME}-${nextToken}`,
      WINDOW_FEATURES,
    );
    if (!win) {
      setStatus("blocked");
      return;
    }
    writeWindowToken(win, nextToken);
    try {
      win.opener = null;
    } catch {
      /* ignore */
    }
    popup.current = win;
    token.current = nextToken;
    writePending(nextToken);
    setError(null);
    setStatus("waiting");
    startInstall(undefined, {
      onSuccess: (response) => {
        const url = response.data?.result?.install_url;
        if (!url) {
          win.close();
          fail("Couldn't start the GitHub install. Try again.");
          return;
        }
        win.location.href = url;
      },
      onError: (e) => {
        win.close();
        fail(getErrorMessage(e, "Couldn't start the GitHub install."));
      },
    });
  };

  const focus = () => popup.current?.focus();

  const dismiss = () => {
    setStatus("idle");
    setError(null);
  };

  useEffect(() => {
    if (!channelSupported()) return undefined;
    const channel = new BroadcastChannel(GITHUB_INSTALL_CHANNEL);
    channel.onmessage = (event) => {
      const data = event.data;
      if (data?.type !== GITHUB_INSTALL_MESSAGE) return;
      refresh();
      if (!token.current || data.token !== token.current) return;
      token.current = null;
      if (data.outcome === "error") {
        setError(data.message || "Couldn't connect GitHub. Try again.");
        setStatus("error");
        return;
      }
      setStatus("idle");
      onFinishedNow.current?.(data.outcome);
    };
    return () => channel.close();
  }, [refresh]);

  useEffect(() => {
    if (status !== "waiting") return undefined;
    const timer = setInterval(() => {
      // No token: the outcome arrived and is about to render, so keep it.
      if (!token.current || !popup.current?.closed) return;
      clearInterval(timer);
      // The outcome can be set but not drawn yet, and then this check still
      // runs once for the old state: it moves on from "waiting" only.
      setStatus((now) => (now === "waiting" ? "checking" : now));
      Promise.resolve(refresh())
        .catch(() => null)
        .then(() => setStatus((now) => (now === "checking" ? "closed" : now)));
    }, CLOSED_POLL_MS);
    return () => clearInterval(timer);
  }, [status, refresh]);

  useEffect(
    () => () => {
      clearPending(token.current);
    },
    [],
  );

  return { open, focus, dismiss, status, error };
}
