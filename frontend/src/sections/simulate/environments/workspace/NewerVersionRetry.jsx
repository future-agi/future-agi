import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { useAnswerNudge } from "src/api/simulate-environments/versions";
import { invalidateBuildQueries } from "src/api/simulate-environments/retryBuild";
import ViewerLock from "../components/ViewerLock";
import { refusalText } from "./evals/refusalText";
import {
  FAILURE_ATTRIBUTION_COPY,
  WORKSPACE_COPY,
} from "./workspace.constants";

const C = FAILURE_ATTRIBUTION_COPY.newerVersion;

const stepsText = (steps = []) =>
  steps
    .map((step) => C.steps[step] || step)
    .filter(Boolean)
    .join(", ");

export default function NewerVersionRetry({ envId, offer, canEdit }) {
  const queryClient = useQueryClient();
  const answer = useAnswerNudge(envId);
  const [confirming, setConfirming] = useState(false);
  const label = offer.triggerAgentVersion?.label || C.unnamed;
  const reuse = offer.facts?.reuse || {};
  const checking = reuse.status === "checking";
  const startOver = reuse.status === "start_over";
  const steps = stepsText(reuse.stepsAgain);
  const redesign = (reuse.stepsAgain || []).includes("design");

  const tryAgain = () =>
    answer.mutate(
      { nudgeId: offer.id, answer: "yes" },
      {
        onSuccess: () => {
          setConfirming(false);
          invalidateBuildQueries(queryClient, envId);
        },
        onError: (error) => {
          setConfirming(false);
          enqueueSnackbar(refusalText(error, C.failed), { variant: "error" });
        },
      },
    );

  let tip = "";
  if (checking) tip = C.checkingTip(label);
  else if (!startOver && steps) tip = C.keepTip(steps);

  return (
    <Box
      data-testid="build-newer-version"
      sx={{
        borderTop: "1px solid",
        borderColor: "divider",
        px: 2,
        py: 1.25,
      }}
    >
      <Stack direction="row" alignItems="center" gap={1.5}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s1", color: "text.primary" }}>
            {C.available(label)}
          </Typography>
          {checking && (
            <Typography
              role="status"
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              {C.checking(label)}
            </Typography>
          )}
          {startOver && (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              {C.startOverNote}
            </Typography>
          )}
        </Box>
        <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
          <Tooltip arrow title={canEdit ? tip : ""}>
            <span>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={!canEdit || checking || answer.isPending}
                onClick={() => (startOver ? setConfirming(true) : tryAgain())}
                startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
              >
                {C.tryOn(label)}
              </Button>
            </span>
          </Tooltip>
        </ViewerLock>
      </Stack>
      <ConfirmDialog
        open={confirming}
        onClose={() => setConfirming(false)}
        closeDisabled={answer.isPending}
        title={C.confirmTitle(label)}
        content={C.confirmContent(steps, redesign)}
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={answer.isPending}
            onClick={tryAgain}
          >
            {C.confirm}
          </Button>
        }
      />
    </Box>
  );
}

NewerVersionRetry.propTypes = {
  envId: PropTypes.string.isRequired,
  offer: PropTypes.shape({
    id: PropTypes.string.isRequired,
    triggerAgentVersion: PropTypes.shape({ label: PropTypes.string }),
    facts: PropTypes.shape({
      firstBuild: PropTypes.bool,
      reuse: PropTypes.shape({
        status: PropTypes.oneOf(["checking", "keep", "start_over"]),
        runsAgainFrom: PropTypes.string,
        stepsAgain: PropTypes.arrayOf(PropTypes.string),
        reason: PropTypes.string,
      }),
    }),
  }).isRequired,
  canEdit: PropTypes.bool,
};
