import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { KeyCap } from "src/sections/common/ux/KeyCap";
import { shortcutAllowed } from "./useShortcuts";
import CopyButton from "./CopyButton";
import { isLaunchBuild, isSurfaceShown } from "src/utils/launchVisibility";

const reasonOf = (error) => {
  if (!error) return null;
  if (typeof error === "string") return error;
  const r = error.response;
  const status = r?.status ?? error.status;
  const msg =
    (typeof r?.data?.result === "string" && r.data.result) ||
    r?.data?.detail ||
    r?.data?.message ||
    error.message;
  if (status === 0 || /network/i.test(String(msg)))
    return "The server didn't answer. Check your connection.";
  return status ? `${status} · ${msg ?? "Request failed"}` : msg ?? null;
};

/**
 * ErrorState — `Couldn't load <thing>.` + the reason + `Retry (R)` +
 * `Copy request id`. `R` retries while it is on screen (not while typing).
 *
 * Props (frozen):
 * @param {string} [props.title]  default `Couldn't load ${thing}.`
 * @param {string} [props.detail]  plain-words line shown instead of the
 *   error's own reason (no status code or server text)
 * @param {string} [props.retryLabel="Retry"]  the retry button's words; a
 *   custom label drops the `R` key hint from the button (the key still works)
 * @param {string} [props.thing="this view"]
 * @param {Error|object|string} [props.error]  axios error, Error or text
 * @param {Function} [props.onRetry]
 * @param {string} [props.requestId]  default: the error's `x-request-id`
 * @param {boolean} [props.compact]
 * @param {object} [props.sx]
 */
export default function ErrorState({
  title,
  detail,
  retryLabel = "Retry",
  thing = "this view",
  error,
  onRetry,
  requestId,
  compact = false,
  sx,
}) {
  const ref = useRef(onRetry);
  ref.current = onRetry;
  useEffect(() => {
    if (!onRetry) return undefined;
    const onKey = (e) => {
      if (e.key !== "r" && e.key !== "R") return;
      if (!shortcutAllowed(e, document.activeElement)) return;
      e.preventDefault();
      ref.current?.();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onRetry]);
  // L6 launch switch (state:errors): Copy request id shows only for an id
  // the browser can really read: a caller's, or the x-request-id header
  // (readable cross-origin only when the API exposes it). A launch build
  // never shows an id from anywhere else.
  const headers = error?.responseHeaders ?? error?.response?.headers;
  const rid =
    requestId ??
    headers?.["x-request-id"] ??
    (isLaunchBuild() ? null : error?.requestId) ??
    null;
  const reason = detail ?? reasonOf(error);
  return (
    <Stack
      alignItems="center"
      textAlign="center"
      gap={1}
      role="alert"
      data-testid="error-state"
      sx={{ py: compact ? 3 : 6, px: 2, maxWidth: 520, mx: "auto", ...sx }}
    >
      {/* The empty states' tile (40 px, rounded square) in the error tint. */}
      <Box
        data-testid="error-state-icon"
        sx={{
          width: 40,
          height: 40,
          borderRadius: 1,
          display: "grid",
          placeItems: "center",
          bgcolor: "error.lighter",
          color: "error.dark",
          mb: 0.5,
        }}
      >
        <Iconify icon="solar:danger-circle-linear" width={20} />
      </Box>
      <Typography
        sx={{ fontSize: 13, lineHeight: "20px", fontWeight: 600 }}
        color="text.primary"
      >
        {title ?? `Couldn't load ${thing}.`}
      </Typography>
      {reason && (
        <Typography
          color="text.secondary"
          sx={{ fontSize: 12, lineHeight: "18px", wordBreak: "break-word" }}
        >
          {reason}
        </Typography>
      )}
      <Stack direction="row" alignItems="center" gap={1} sx={{ mt: 0.5 }}>
        {onRetry && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={onRetry}
            startIcon={<Iconify icon="solar:refresh-linear" width={16} />}
            endIcon={
              retryLabel === "Retry" ? (
                <KeyCap sx={{ height: 18, minWidth: 18, typography: "s3" }}>
                  R
                </KeyCap>
              ) : undefined
            }
          >
            {retryLabel}
          </Button>
        )}
        {isSurfaceShown("errors.requestId") && rid && (
          <Stack direction="row" alignItems="center" gap={0.25}>
            <Typography typography="s3" color="text.secondary">
              Request id
            </Typography>
            <CopyButton value={rid} tooltip="Copy request id" />
          </Stack>
        )}
      </Stack>
    </Stack>
  );
}

ErrorState.propTypes = {
  title: PropTypes.string,
  detail: PropTypes.string,
  retryLabel: PropTypes.string,
  thing: PropTypes.string,
  error: PropTypes.oneOfType([PropTypes.object, PropTypes.string]),
  onRetry: PropTypes.func,
  requestId: PropTypes.string,
  compact: PropTypes.bool,
  sx: PropTypes.object,
};
