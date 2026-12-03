import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { integrationKeys, useStartGitHubInstall } from "src/api/integrations";
import { getErrorMessage } from "./utils";

export const GITHUB_INSTALL_MESSAGE = "futureagi:github-install";

const WINDOW_NAME = "futureagi-github-install";
const WINDOW_FEATURES = "popup,width=1020,height=760";
const OPENER_FLAG = "__futureagiGitHubInstall";
const CLOSED_POLL_MS = 700;

const openerWaiting = () => {
  try {
    return (
      !!window.opener &&
      !window.opener.closed &&
      window.opener.location.origin === window.location.origin &&
      window.opener[OPENER_FLAG] === true
    );
  } catch {
    return false;
  }
};

export function reportToOpener(result) {
  if (!openerWaiting()) return false;
  window.opener.postMessage(
    { type: GITHUB_INSTALL_MESSAGE, ...result },
    window.location.origin,
  );
  window.close();
  return true;
}

export default function useGitHubInstallWindow({ onFinished } = {}) {
  const queryClient = useQueryClient();
  const { mutate: startInstall } = useStartGitHubInstall();
  const [status, setStatus] = useState("idle");
  const [error, setError] = useState(null);
  const popup = useRef(null);
  const finished = useRef(false);
  const onFinishedNow = useRef(onFinished);
  onFinishedNow.current = onFinished;

  const refresh = useCallback(
    () => queryClient.invalidateQueries({ queryKey: integrationKeys.all }),
    [queryClient],
  );

  const fail = (message) => {
    window[OPENER_FLAG] = false;
    setError(message);
    setStatus("error");
  };

  const open = () => {
    const win = window.open("", WINDOW_NAME, WINDOW_FEATURES);
    if (!win) {
      setStatus("blocked");
      return;
    }
    popup.current = win;
    finished.current = false;
    window[OPENER_FLAG] = true;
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
    const receive = (event) => {
      if (event.origin !== window.location.origin) return;
      if (event.data?.type !== GITHUB_INSTALL_MESSAGE) return;
      finished.current = true;
      window[OPENER_FLAG] = false;
      refresh();
      if (event.data.outcome === "error") {
        setError(event.data.message || "Couldn't connect GitHub. Try again.");
        setStatus("error");
        return;
      }
      setStatus("idle");
      onFinishedNow.current?.(event.data.outcome);
    };
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [refresh]);

  useEffect(() => {
    if (status !== "waiting") return undefined;
    const timer = setInterval(() => {
      if (!popup.current?.closed) return;
      clearInterval(timer);
      if (finished.current) return;
      window[OPENER_FLAG] = false;
      refresh();
      setStatus("closed");
    }, CLOSED_POLL_MS);
    return () => clearInterval(timer);
  }, [status, refresh]);

  useEffect(
    () => () => {
      window[OPENER_FLAG] = false;
    },
    [],
  );

  return { open, focus, dismiss, status, error };
}
