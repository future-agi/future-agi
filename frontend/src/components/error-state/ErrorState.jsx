import React from "react";
import PropTypes from "prop-types";

import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";

import EmptyContent from "src/components/empty-content";
import Iconify from "src/components/iconify";
import { statusColors } from "src/utils/runStatus";

// Design System error state: the empty-state layout with the icon square in
// status.danger, a plain-language title, the detail in tertiary text and a
// Retry action when a retry function exists (disabled while `retrying`).

export function RetryButton({ onClick, retrying = false }) {
  return (
    <Button
      variant="outlined"
      color="inherit"
      size="small"
      aria-busy={retrying ? "true" : undefined}
      startIcon={
        retrying ? (
          <CircularProgress size={14} color="inherit" />
        ) : (
          <Iconify icon="solar:refresh-linear" width={14} />
        )
      }
      onClick={onClick}
      disabled={retrying}
    >
      {retrying ? "Retrying…" : "Retry"}
    </Button>
  );
}

RetryButton.propTypes = {
  onClick: PropTypes.func.isRequired,
  retrying: PropTypes.bool,
};

/**
 * @param {{
 *   title?: import("react").ReactNode,
 *   detail?: import("react").ReactNode,
 *   onRetry?: () => unknown,
 *   retrying?: boolean,
 *   sx?: object,
 *   [key: string]: unknown,
 * }} props
 */
export default function ErrorState({
  title = "Something went wrong",
  detail,
  onRetry,
  action,
  retrying = false,
  sx,
  ...other
}) {
  return (
    <EmptyContent
      icon="solar:danger-triangle-linear"
      tone={(theme) => statusColors(theme, "danger")}
      title={title}
      description={detail}
      action={
        action ??
        (onRetry ? (
          <RetryButton onClick={onRetry} retrying={retrying} />
        ) : undefined)
      }
      sx={sx}
      {...other}
    />
  );
}

ErrorState.propTypes = {
  title: PropTypes.node,
  detail: PropTypes.node,
  onRetry: PropTypes.func,
  action: PropTypes.node,
  retrying: PropTypes.bool,
  sx: PropTypes.object,
};
