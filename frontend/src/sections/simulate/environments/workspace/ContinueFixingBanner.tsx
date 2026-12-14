import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button, IconButton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";

import {
  clearReturnToIssue,
  continueFixingHref,
  readReturnToIssue,
} from "./returnToIssue";

export interface ContinueFixingBannerProps {
  ready: boolean;
}

// Inline return path after building an environment from an Error Feed issue:
// once the environment is Ready, takes the user straight back to the issue
// with Run Epoch open.
export default function ContinueFixingBanner({
  ready,
}: ContinueFixingBannerProps) {
  const navigate = useNavigate();
  const [context, setContext] = useState(() => readReturnToIssue());

  if (!ready || !context) return null;

  const handleContinue = () => {
    const href = continueFixingHref(context.clusterId);
    clearReturnToIssue();
    setContext(null);
    navigate(href);
  };

  const handleDismiss = () => {
    clearReturnToIssue();
    setContext(null);
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      role="status"
      data-testid="continue-fixing-banner"
      sx={{
        px: 3,
        py: 1.25,
        bgcolor: "status.info.bg",
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Iconify
        icon="solar:magic-stick-3-linear"
        width={16}
        sx={{ color: "status.info.fg", flexShrink: 0 }}
      />
      <Typography
        noWrap
        sx={{
          typography: "s1",
          fontWeight: 500,
          color: "status.info.fg",
          flex: context.title ? undefined : 1,
          flexShrink: context.title ? 0 : undefined,
        }}
      >
        {context.title
          ? "Ready to fix:"
          : "Ready to continue fixing this issue"}
      </Typography>
      {context.title ? (
        <Typography
          noWrap
          sx={{
            typography: "s1",
            color: "text.secondary",
            flex: 1,
            minWidth: 0,
          }}
        >
          {context.title}
        </Typography>
      ) : null}
      <Button
        size="small"
        variant="contained"
        color="primary"
        onClick={handleContinue}
        sx={{ flexShrink: 0 }}
      >
        Continue fixing
      </Button>
      <IconButton
        size="small"
        aria-label="Dismiss"
        onClick={handleDismiss}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      >
        <Iconify icon="solar:close-linear" width={16} />
      </IconButton>
    </Stack>
  );
}
