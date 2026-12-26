import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  integrationKeys,
  useStartGitHubInstall,
  useStartSlackInstall,
} from "src/api/integrations";
import { INSTALL_FLOWS } from "./constants";
import { getErrorMessage } from "./utils";

export const OAUTH_INSTALL_MESSAGE = "futureagi:integration-oauth-install";
export const OAUTH_INSTALL_CHANNEL = "futureagi-integration-oauth-install";
export const OAUTH_INSTALL_PENDING = "futureagi:integration-oauth-pending";
export const OAUTH_INSTALL_WINDOW = "futureagi:integration-oauth-window";
export const OAUTH_INSTALL_WINDOW_NAME = "futureagi-integration-oauth";

const WINDOW_FEATURES = "popup,width=1020,height=760";
const PENDING_MS = 30 * 60 * 1000;
const CLOSED_POLL_MS = 700;

const channelSupported = () => typeof BroadcastChannel !== "undefined";

const readPending = () => {
  try {
    const pending = JSON.parse(
      window.localStorage.getItem(OAUTH_INSTALL_PENDING) || "null",
    );
    return pending && Date.now() - Number(pending.at) < PENDING_MS
      ? pending
      : null;
  } catch {
    return null;
  }
};

const writePending = (token, platform) => {
  try {
    window.localStorage.setItem(
      OAUTH_INSTALL_PENDING,
      JSON.stringify({ token, platform, at: Date.now() }),
    );
  } catch {
    return;
  }
};

const clearPending = (token) => {
  try {
    if (token && readPending()?.token === token) {
      window.localStorage.removeItem(OAUTH_INSTALL_PENDING);
    }
  } catch {
    return;
  }
};

const readWindowToken = () => {
  try {
    return window.sessionStorage.getItem(OAUTH_INSTALL_WINDOW) || "";
  } catch {
    return "";
  }
};

const writeWindowToken = (win, token) => {
  try {
    win.sessionStorage.setItem(OAUTH_INSTALL_WINDOW, token);
  } catch {
    return;
  }
};

const clearWindowToken = () => {
  try {
    window.sessionStorage.removeItem(OAUTH_INSTALL_WINDOW);
  } catch {
    return;
  }
};

const newToken = () =>
  window.crypto?.randomUUID?.() ||
  `${Date.now()}-${Math.random().toString(36).slice(2)}`;

export function reportOAuthInstallOutcome(result) {
  if (!channelSupported()) return false;
  const windowToken = readWindowToken();
  if (windowToken) clearWindowToken();
  const pending = windowToken ? readPending() : null;
  const channel = new BroadcastChannel(OAUTH_INSTALL_CHANNEL);
  if (
    pending &&
    pending.token === windowToken &&
    (!result.platform || !pending.platform || pending.platform === result.platform)
  ) {
    clearPending(pending.token);
    channel.postMessage({
      type: OAUTH_INSTALL_MESSAGE,
      token: pending.token,
      ...result,
    });
    channel.close();
    window.close();
    return true;
  }
  channel.postMessage({
    type: OAUTH_INSTALL_MESSAGE,
    platform: result.platform,
    outcome: result.outcome,
  });
  channel.close();
  return false;
}

export default function useIntegrationOAuthWindow({
  onOutcome,
  onFinished,
} = {}) {
  const queryClient = useQueryClient();
  const { mutate: startSlackInstall } = useStartSlackInstall();
  const { mutate: startGitHubInstall } = useStartGitHubInstall();
  const [status, setStatus] = useState("idle");
  const [platform, setPlatform] = useState(null);
  const [error, setError] = useState(null);
  const popup = useRef(null);
  const token = useRef(null);
  const lastLaunch = useRef(null);
  const onOutcomeNow = useRef(onOutcome);
  onOutcomeNow.current = onOutcome;
  const onFinishedNow = useRef(onFinished);
  onFinishedNow.current = onFinished;

  const refresh = useCallback(
    () => queryClient.refetchQueries({ queryKey: integrationKeys.all }),
    [queryClient],
  );

  const fail = useCallback((message) => {
    clearPending(token.current);
    token.current = null;
    setError(message);
    setStatus("error");
  }, []);

  const open = useCallback(
    (platformId, { connectionId } = {}) => {
      const flow = INSTALL_FLOWS[platformId];
      if (!flow) return;
      lastLaunch.current = { platformId, connectionId };
      setPlatform(platformId);
      setError(null);

      const nextToken = newToken();
      const win = window.open(
        "",
        `${OAUTH_INSTALL_WINDOW_NAME}-${platformId}-${nextToken}`,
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
      writePending(nextToken, platformId);
      setStatus("waiting");

      const start =
        platformId === "github" ? startGitHubInstall : startSlackInstall;
      const payload =
        platformId === "slack" && connectionId ? connectionId : undefined;
      start(payload, {
        onSuccess: (response) => {
          const url = response.data?.result?.[flow.urlField];
          if (!url) {
            win.close();
            fail(
              `Could not start ${flow.label} authorization. Please try again.`,
            );
            return;
          }
          win.location.href = url;
        },
        onError: (e) => {
          win.close();
          fail(getErrorMessage(e, `Could not connect ${flow.label}.`));
        },
      });
    },
    [fail, startGitHubInstall, startSlackInstall],
  );

  const retry = useCallback(() => {
    if (!lastLaunch.current) return;
    open(lastLaunch.current.platformId, {
      connectionId: lastLaunch.current.connectionId,
    });
  }, [open]);

  const focus = useCallback(() => {
    popup.current?.focus();
  }, []);

  const dismiss = useCallback(() => {
    clearPending(token.current);
    token.current = null;
    setStatus("idle");
    setError(null);
  }, []);

  useEffect(() => {
    if (!channelSupported()) return undefined;
    const channel = new BroadcastChannel(OAUTH_INSTALL_CHANNEL);
    channel.onmessage = (event) => {
      const data = event.data;
      if (data?.type !== OAUTH_INSTALL_MESSAGE) return;
      refresh();
      if (!token.current || data.token !== token.current) return;
      token.current = null;
      if (data.outcome === "error") {
        const label = INSTALL_FLOWS[data.platform]?.label || "the integration";
        setError(data.message || `Could not connect ${label}. Please try again.`);
        setStatus("error");
        return;
      }
      setStatus("idle");
      onOutcomeNow.current?.(data);
      onFinishedNow.current?.(data.outcome, data.platform);
    };
    return () => channel.close();
  }, [refresh]);

  useEffect(() => {
    if (status !== "waiting") return undefined;
    const timer = setInterval(() => {
      // No token: the outcome arrived and is about to render, so keep it.
      if (!token.current || !popup.current?.closed) return;
      clearInterval(timer);
      // `closed` also reads true while the window is still open once the
      // provider or our callback answers with Cross-Origin-Opener-Policy,
      // because that moves the window into a new browsing context group.
      // Keep the token and pending entry so the window can still report its
      // outcome and close itself; open(), dismiss() and unmount clear them.
      setStatus("checking");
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

  return { open, retry, focus, dismiss, status, platform, error };
}
