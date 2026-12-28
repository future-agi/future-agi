import PropTypes from "prop-types";
import { Alert, Button, Stack, Typography } from "@mui/material";
import {
  LIVE_RUN_PLAN_COPY as COPY,
  RUN_SUBMIT_OUTCOME,
} from "./liveRunPlan.constants";
import { formatRunNotCreatedMessage } from "./runErrors";

/**
 * @typedef {object} RunSubmitOutcomeBannerProps
 * @property {object | null} [notCreatedError] The failed request, when the server says it created no run.
 * @property {import("./unconfirmedSubmissionStore").UnconfirmedSubmission | null} [unconfirmedSubmission]
 * @property {boolean} [findingSubmittedRun]
 * @property {{ statusCode?: number } | null} [findSubmittedRunError]
 * @property {(idempotencyKey: string) => void} [onFindSubmittedRun]
 * @property {() => void} [onOpenRunsTab]
 */

/** @param {RunSubmitOutcomeBannerProps} props */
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
            sx={{ whiteSpace: "nowrap" }}
          >
            {findingSubmittedRun
              ? COPY.findingSubmittedRun
              : COPY.findSubmittedRun}
          </Button>
        }
        sx={{
          alignItems: "flex-start",
          flexWrap: "wrap",
          rowGap: 1,
          "& .MuiAlert-message": {
            minWidth: 0,
            flex: "1 1 220px",
            overflowWrap: "break-word",
          },
          "& .MuiAlert-action": {
            pt: 0,
            pl: 1,
            ml: "auto",
            alignSelf: "center",
            flexShrink: 0,
          },
        }}
      >
        <Typography sx={{ typography: "s2", overflowWrap: "break-word" }}>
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
      <Alert
        severity="error"
        role="alert"
        data-testid="run-submit-not-created"
        sx={{
          alignItems: "flex-start",
          "& .MuiAlert-message": {
            minWidth: 0,
            overflowWrap: "break-word",
          },
        }}
      >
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
