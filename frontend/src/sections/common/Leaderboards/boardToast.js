// Toasts the leaderboard screens raise. Each belongs to the page it speaks
// about, so it closes when the person moves to another page, and it closes
// when a drawer opens over it. A toast made for the page about to open
// (created -> the new board) stays.
import { useEffect } from "react";
import { useLocation } from "react-router-dom";
import { closeSnackbar, enqueueSnackbar } from "notistack";

const live = new Map(); // key -> the path the toast belongs to
let seq = 0;

/** Show a success toast that belongs to `path` (default: this page). */
export function boardToast(message, path = window.location.pathname) {
  seq += 1;
  const key = `leaderboard-toast-${seq}`;
  enqueueSnackbar(message, {
    variant: "success",
    key,
    onExited: () => live.delete(key),
  });
  live.set(key, path);
}

/** Close every board toast that does not belong to `keepPath`. */
export function dismissBoardToasts(keepPath = null) {
  live.forEach((path, key) => {
    if (path === keepPath) return;
    live.delete(key);
    try {
      closeSnackbar(key);
    } catch {
      // No toast host is mounted, so there is nothing on screen to close.
    }
  });
}

/** Close the toasts of other pages whenever the route changes. */
export function useDismissToastsOnLeave() {
  const { pathname } = useLocation();
  useEffect(() => {
    dismissBoardToasts(pathname);
  }, [pathname]);
  // Leaving the leaderboard screens for any other page closes what is left
  // (a toast made for the page that is opening stays).
  useEffect(() => () => dismissBoardToasts(window.location.pathname), []);
}
