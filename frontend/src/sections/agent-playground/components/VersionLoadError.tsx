import React from "react";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Stack from "@mui/material/Stack";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import { getInlineLoadErrorMessage } from "src/utils/errorUtils";

export interface VersionLoadErrorProps {
  error: unknown;
  onRetry: () => unknown;
  retrying?: boolean;
  onOpenActiveVersion?: () => void;
  sx?: Record<string, unknown>;
}

export default function VersionLoadError({
  error,
  onRetry,
  retrying = false,
  onOpenActiveVersion,
  sx,
}: VersionLoadErrorProps) {
  const action = onOpenActiveVersion ? (
    <Stack direction="row" spacing={1}>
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
        onClick={onRetry}
        disabled={retrying}
      >
        {retrying ? "Retrying…" : "Retry"}
      </Button>
      <Button
        variant="contained"
        color="primary"
        size="small"
        onClick={onOpenActiveVersion}
      >
        Open active version
      </Button>
    </Stack>
  ) : undefined;

  return (
    <ErrorState
      role="alert"
      title="Couldn't load this version"
      detail={getInlineLoadErrorMessage(error, "Try again in a moment.")}
      onRetry={onRetry}
      retrying={retrying}
      action={action}
      sx={sx}
    />
  );
}
