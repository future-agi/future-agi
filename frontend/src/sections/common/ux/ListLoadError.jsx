import React from "react";
import PropTypes from "prop-types";
import ErrorState from "./ErrorState";

/**
 * What a list shows when its read failed: what happened, what to do, and a
 * Try again button. Never a status code, raw message or JSON. A list that
 * came back empty is a different state and keeps its own empty screen.
 */
// Offline, or a request that never got an answer: the connection is the
// likely cause. Anything the server answered (5xx and the like) is not.
export function causeOf(error) {
  if (typeof navigator !== "undefined" && navigator.onLine === false)
    return "offline";
  if (error && typeof error === "object") {
    const status = error.response?.status ?? error.statusCode ?? error.status;
    if (status) return "server";
    if (error.code === "ERR_NETWORK" || /network/i.test(error.message ?? ""))
      return "offline";
  }
  return "server";
}

const DETAIL = {
  offline:
    "You appear to be offline. Check your connection and try\u00a0again.",
  server: "Try again in a moment.",
};

export default function ListLoadError({
  thing,
  error,
  cause,
  onRetry,
  compact,
  sx,
}) {
  return (
    <ErrorState
      title={`Couldn't load ${thing}`}
      detail={DETAIL[cause ?? causeOf(error)]}
      retryLabel="Try again"
      thing={thing}
      error={error}
      onRetry={onRetry}
      compact={compact}
      // One top offset for every list: the caller's sx can move it sideways,
      // not up or down, so the error sits at the same height everywhere.
      sx={{ ...sx, mt: 0, pt: compact ? 3 : 6 }}
    />
  );
}

ListLoadError.propTypes = {
  thing: PropTypes.string.isRequired,
  error: PropTypes.oneOfType([PropTypes.object, PropTypes.string]),
  // "offline" or "server"; derived from the error when not given.
  cause: PropTypes.oneOf(["offline", "server"]),
  onRetry: PropTypes.func,
  compact: PropTypes.bool,
  sx: PropTypes.object,
};
