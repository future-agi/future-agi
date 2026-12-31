import React from "react";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import ErrorState, { RetryButton } from "src/components/error-state";
import { getInlineLoadErrorMessage } from "src/utils/errorUtils";

export interface VersionLoadErrorProps {
  error: unknown;
  onRetry: () => unknown;
  retrying?: boolean;
  recoveryLabel?: string;
  onRecover?: () => void;
  sx?: Record<string, unknown>;
}

export default function VersionLoadError({
  error,
  onRetry,
  retrying = false,
  recoveryLabel,
  onRecover,
  sx,
}: VersionLoadErrorProps) {
  const action = recoveryLabel ? (
    <Stack direction="row" spacing={1}>
      <RetryButton onClick={onRetry} retrying={retrying} />
      <Button
        variant="contained"
        color="primary"
        size="small"
        onClick={onRecover}
      >
        {recoveryLabel}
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
