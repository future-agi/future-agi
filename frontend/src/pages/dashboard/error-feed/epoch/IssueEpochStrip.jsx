import PropTypes from "prop-types";
import { Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { RouterLink } from "src/routes/components";
import {
  useIssueEpoch,
  useStopIssueEpoch,
} from "src/api/errorFeed/epochFromIssue";
import { useLinkedEnvironments } from "src/api/simulate-environments/evidenceReview";
import { fixErrorOf } from "src/api/simulate-environments/fixRuns";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";

import {
  epochHref,
  epochIcon,
  epochKey,
  epochLabel,
  epochLabelLong,
  epochSentence,
  isEpochLive,
  secondaryActions,
} from "./issueEpochView";

function StopJob({ jobId }) {
  const stop = useStopIssueEpoch(jobId);
  return (
    <Button
      size="small"
      variant="outlined"
      disabled={stop.isPending}
      onClick={() =>
        stop.mutate(undefined, {
          onError: (e) =>
            enqueueSnackbar(
              fixErrorOf(e).message || "Could not stop the epoch",
              { variant: "error" },
            ),
        })
      }
      sx={{ color: "text.secondary" }}
    >
      Stop
    </Button>
  );
}
StopJob.propTypes = { jobId: PropTypes.string.isRequired };

// The issue's epoch in one line under the header: its state, what it means, and the
// other ways on. When no epoch exists and the project is not linked to an agent,
// explains the link-agent prerequisite in the same bar.
export default function IssueEpochStrip({
  clusterId,
  projectId,
  projectName,
  onRunAgain,
}) {
  const { allowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const { status } = useIssueEpoch({ clusterId, projectId });
  const key = epochKey(status);
  const linked = useLinkedEnvironments(projectId, {
    enabled: allowed && !key && Boolean(projectId),
  });
  if (!allowed) return null;
  if (!key) {
    const unlinked = linked.isSuccess && (linked.data?.length ?? 0) === 0;
    if (!unlinked) return null;
    const label = projectName || "This project";
    return (
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        data-testid="issue-unlinked-strip"
        sx={{
          px: 2,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Iconify
          icon="solar:info-circle-linear"
          width={16}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`${label} isn't linked to an agent. Link the agent whose traces land there to run an epoch on this issue.`}
        </Typography>
      </Stack>
    );
  }
  const mark = epochIcon(status);
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1.5}
      data-testid="issue-epoch-strip"
      sx={{
        px: 2,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <StatusBadge
        status={isEpochLive(status) ? "running" : key}
        label={epochLabel(status)}
        role={mark.role}
        title={epochLabelLong(status)}
        size="sm"
      />
      <Typography
        sx={{ typography: "s1", color: "text.secondary", flex: 1, minWidth: 0 }}
      >
        {epochSentence(status)}
      </Typography>
      {secondaryActions(status).map((action) => {
        if (action.kind === "view") {
          return (
            <Button
              key="view"
              size="small"
              variant="outlined"
              component={RouterLink}
              href={epochHref(status.epoch)}
            >
              {action.label}
            </Button>
          );
        }
        if (action.kind === "stop") {
          return <StopJob key="stop" jobId={status.jobId} />;
        }
        return (
          <Button
            key="again"
            size="small"
            variant="outlined"
            onClick={onRunAgain}
          >
            {action.label}
          </Button>
        );
      })}
    </Stack>
  );
}

IssueEpochStrip.propTypes = {
  clusterId: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  projectName: PropTypes.string,
  onRunAgain: PropTypes.func.isRequired,
};
