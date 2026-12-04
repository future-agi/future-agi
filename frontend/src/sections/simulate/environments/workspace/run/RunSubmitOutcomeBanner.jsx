import PropTypes from "prop-types";
import { Alert, Button, Stack, Typography } from "@mui/material";
import {
  LIVE_RUN_PLAN_COPY as COPY,
  RUN_SUBMIT_OUTCOME,
} from "./liveRunPlan.constants";
import { formatRunNotCreatedMessage } from "./runErrors";

export default function RunSubmitOutcomeBanner({
  notCreatedError = null,
  unconfirmedSubmission = null,
  findingSubmittedRun = false,
  findSubmittedRunError = null,
  onFindSubmittedRun,
  onOpenRunsTab,
}) {
  if (
    unconfirmedSubmission?.code === RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED
  ) {
    const lookupMessage =
      findSubmittedRunError?.statusCode === 404
        ? COPY.submittedRunNotFound
        : COPY.submittedRunLookupError;

    return (
      <Alert
        severity="warning"
        role="status"
        data-testid="run-submit-unconfirmed"
        action={
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={
              findingSubmittedRun || !unconfirmedSubmission.idempotencyKey
            }
            onClick={() =>
              onFindSubmittedRun?.(unconfirmedSubmission.idempotencyKey)
            }
          >
            {findingSubmittedRun
              ? COPY.findingSubmittedRun
              : COPY.findSubmittedRun}
          </Button>
        }
        sx={{ alignItems: "center" }}
      >
        <Typography sx={{ typography: "s2" }}>
          {COPY.submitUnconfirmedMessage}
        </Typography>
        {findSubmittedRunError && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{ mt: 0.5 }}
          >
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {lookupMessage}
            </Typography>
            {onOpenRunsTab && (
              <Button size="small" color="inherit" onClick={onOpenRunsTab}>
                {COPY.openRuns}
              </Button>
            )}
          </Stack>
        )}
      </Alert>
    );
  }

  if (notCreatedError) {
    return (
      <Alert severity="error" role="alert" data-testid="run-submit-not-created">
        {formatRunNotCreatedMessage(notCreatedError)}
      </Alert>
    );
  }

  return null;
}

RunSubmitOutcomeBanner.propTypes = {
  notCreatedError: PropTypes.object,
  unconfirmedSubmission: PropTypes.shape({
    code: PropTypes.string,
    idempotencyKey: PropTypes.string,
  }),
  findingSubmittedRun: PropTypes.bool,
  findSubmittedRunError: PropTypes.object,
  onFindSubmittedRun: PropTypes.func,
  onOpenRunsTab: PropTypes.func,
};
