import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button, IconButton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";

import {
  clearReturnToTopic,
  readReturnToTopic,
  topicStepHref,
} from "./returnToTopic";

export interface ReturnToTopicBannerProps {
  environmentId?: string | null;
  // The environment is built and takes sessions.
  ready: boolean;
}

// The way back from an environment to the Insights topic it was opened from:
// while it is built, that the topic's sessions can be added once it is
// ready; when it is, the step that adds them.
export default function ReturnToTopicBanner({
  environmentId,
  ready,
}: ReturnToTopicBannerProps) {
  const navigate = useNavigate();
  const [context, setContext] = useState(() => readReturnToTopic());

  if (!context || context.environmentId !== environmentId) return null;

  const leave = (href?: string) => {
    clearReturnToTopic();
    setContext(null);
    if (href) navigate(href);
  };
  const adds = context.waits && ready;
  const text = !context.waits
    ? `Opened from “${context.name}” in Insights`
    : ready
      ? `Ready for the sessions of “${context.name}”`
      : `Being built for “${context.name}”. Add its sessions when it is ready.`;

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      role="status"
      data-testid="return-to-topic-banner"
      sx={{
        px: { xs: 2, sm: 3 },
        py: 1.25,
        bgcolor: "status.info.bg",
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Typography
        sx={{
          typography: "s1",
          fontWeight: 500,
          color: "status.info.fg",
          flex: 1,
          minWidth: 0,
        }}
      >
        {text}
      </Typography>
      <Button
        size="small"
        variant={adds ? "contained" : "outlined"}
        color={adds ? "primary" : "inherit"}
        onClick={() => leave(adds ? topicStepHref(context.href) : context.href)}
        sx={{ flexShrink: 0 }}
      >
        {adds ? "Add them" : "Back to topic"}
      </Button>
      <IconButton
        size="small"
        aria-label="Dismiss"
        onClick={() => leave()}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      >
        <Iconify icon="solar:close-linear" width={14} />
      </IconButton>
    </Stack>
  );
}
