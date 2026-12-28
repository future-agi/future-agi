import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button, IconButton, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";

import { BUILD_STATUS, ENV_STATUS } from "../myEnvironments.constants";
import {
  CONNECTING_AGENT,
  NEW_ENVIRONMENT,
  clearReturnToTopic,
  readReturnToTopic,
  topicStepHref,
  type ReturnToTopicContext,
} from "./returnToTopic";

export interface ReturnToTopicBannerProps {
  // The environment shown, `CONNECTING_AGENT` on a page that connects an agent,
  // or `NEW_ENVIRONMENT` where one is built.
  environmentId?: string | null;
  // How the environment's build stands (`BUILD_STATUS`), and its status.
  buildStatus?: string | null;
  status?: string | null;
  // On an agent's own page, the tracing project linked to it, null for none:
  // the topic's step knows it by that. Left out where there is no agent yet.
  linkedProjectId?: string | null;
}

const STOPPED_STATUSES: ReadonlySet<string> = new Set([
  ENV_STATUS.CANCELLING,
  ENV_STATUS.CANCELLED,
  ENV_STATUS.EXPIRED,
]);

function buildState({ buildStatus, status }: ReturnToTopicBannerProps) {
  if (buildStatus === BUILD_STATUS.READY) return "ready";
  if (buildStatus === BUILD_STATUS.FAILED || STOPPED_STATUSES.has(status ?? ""))
    return "stopped";
  return buildStatus === BUILD_STATUS.NEEDS_INPUT ? "asks" : "building";
}

function wordsOf(
  { href, name, units, waits, filtered, environmentId }: ReturnToTopicContext,
  state: string,
  linkedProjectId?: string | null,
) {
  if (environmentId === CONNECTING_AGENT) {
    if (linkedProjectId === undefined)
      return `Once your agent is connected, go back to “${name}” to build its environment.`;
    // The topic's address names its project.
    return linkedProjectId && href.split("/").includes(linkedProjectId)
      ? `Your agent is connected. Go back to “${name}” to build its environment.`
      : `Link this agent to the project of “${name}”, then go back to build its environment.`;
  }
  if (environmentId === NEW_ENVIRONMENT)
    return `Build an environment for “${name}” here. Its page leads back to add the ${units}.`;
  if (!waits)
    return filtered
      ? `Opened from “${name}” in Insights. Its filter is not kept: you go back to the whole topic.`
      : `Opened from “${name}” in Insights`;
  if (state === "ready") return `Ready for the ${units} of “${name}”`;
  if (state === "asks")
    return `Waits for your answer. Then it is built for “${name}”.`;
  if (state === "stopped")
    return `The build for “${name}” stopped, so it takes no ${units}.`;
  return `Being built for “${name}”. Add its ${units} when it is ready.`;
}

// The way back from an environment to the Insights topic it was opened from:
// while it is built, that the topic's sessions can be added once it is
// ready; when it is, the step that adds them.
export default function ReturnToTopicBanner({
  environmentId,
  buildStatus,
  status,
  linkedProjectId,
}: ReturnToTopicBannerProps) {
  const navigate = useNavigate();
  const [context, setContext] = useState(() => readReturnToTopic());

  if (!context || context.environmentId !== environmentId) return null;

  const leave = (href?: string) => {
    clearReturnToTopic();
    setContext(null);
    if (href) navigate(href);
  };
  const state = buildState({ buildStatus, status });
  const adds = context.waits && state === "ready";
  // Where the step goes on, not only the page.
  const goesOn = environmentId === CONNECTING_AGENT;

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
        {wordsOf(context, state, linkedProjectId)}
      </Typography>
      {adds ? (
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => leave(topicStepHref(context.href))}
          sx={{ flexShrink: 0 }}
        >
          Add them
        </Button>
      ) : (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={() =>
            leave(goesOn ? topicStepHref(context.href) : context.href)
          }
          sx={{ flexShrink: 0 }}
        >
          Back to topic
        </Button>
      )}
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
