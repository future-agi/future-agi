import PropTypes from "prop-types";
import { Alert, Button, Stack, Typography } from "@mui/material";

import { isTransientCode } from "./askLaunch";
import { creditsLabel } from "./askModel";

/*
  What Ask a question and Use an evaluation show under the form: a failed check
  or launch, and the footer with the price and Evaluate.
*/

const UNANSWERED =
  "An earlier launch on this run got no answer and may have started: look for it in the results before evaluating again.";

/**
 * A launch failure (`notice`) or a failed check (`error`). Check again is
 * offered only for a check that may pass if sent again unchanged. While a
 * launch on the run is `unanswered` and no notice says so, that stays said.
 */
export function AskFailure({
  testId,
  notice,
  error,
  retryable,
  unanswered,
  onRetry,
}) {
  return (
    <>
      {unanswered && !notice && <Alert severity="info">{UNANSWERED}</Alert>}
      {(notice || error) && (
        <Alert
          severity="error"
          data-testid={testId}
          action={
            error && !notice && retryable ? (
              <Button variant="outlined" color="inherit" size="small" onClick={onRetry}>
                Check again
              </Button>
            ) : undefined
          }
        >
          {notice || error}
        </Alert>
      )}
    </>
  );
}
AskFailure.propTypes = {
  testId: PropTypes.string.isRequired,
  notice: PropTypes.string,
  error: PropTypes.string,
  retryable: PropTypes.bool,
  unanswered: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};

/**
 * The check's own refusal: why the launch would be refused now. Check again
 * is offered when the refusal says to try again in a moment, as it is for a
 * refused check with the same code.
 */
export function AskRefusal({ testId, refusal, onRetry }) {
  if (!refusal) return null;
  return (
    <Alert
      severity="warning"
      data-testid={testId}
      action={
        isTransientCode(refusal.code) ? (
          <Button variant="outlined" color="inherit" size="small" onClick={onRetry}>
            Check again
          </Button>
        ) : undefined
      }
    >
      {refusal.message}
    </Alert>
  );
}
AskRefusal.propTypes = {
  testId: PropTypes.string.isRequired,
  refusal: PropTypes.shape({
    code: PropTypes.string,
    message: PropTypes.string,
  }),
  onRetry: PropTypes.func.isRequired,
};

/** The check's price in words, or `waiting` before there is a check. */
const priceOf = (check, waiting) =>
  check
    ? creditsLabel(check.credits_estimate) ||
      (check.priced_by_use?.length
        ? "priced on what it uses"
        : "no credits charged")
    : waiting;

/**
 * Pinned to the bottom while the form is short, and sticky once it scrolls,
 * so adding a question or an example never moves it.
 */
export default function AskFooter({
  check,
  waiting,
  shownN,
  canLaunch,
  launching,
  onLaunch,
  onCancel,
  aside,
}) {
  return (
    <Stack
      spacing={0.75}
      sx={{
        mt: "auto",
        position: "sticky",
        bottom: 0,
        zIndex: 1,
        bgcolor: "background.paper",
        borderTop: 1,
        borderColor: "divider",
        py: 1.5,
      }}
    >
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        Extra to the run&apos;s task checks · {priceOf(check, waiting)}.
      </Typography>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        <Button
          variant="contained"
          color="primary"
          disabled={!canLaunch}
          onClick={onLaunch}
        >
          {launching
            ? "Starting…"
            : `Evaluate ${shownN} ${shownN === 1 ? "trial" : "trials"}`}
        </Button>
        {onCancel && (
          <Button onClick={onCancel} sx={{ color: "text.secondary" }}>
            Cancel
          </Button>
        )}
        {aside && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {aside}
          </Typography>
        )}
      </Stack>
    </Stack>
  );
}
AskFooter.propTypes = {
  // The check shown, if any: its price.
  check: PropTypes.object,
  // The price line before there is a check.
  waiting: PropTypes.string.isRequired,
  shownN: PropTypes.number.isRequired,
  canLaunch: PropTypes.bool.isRequired,
  launching: PropTypes.bool.isRequired,
  onLaunch: PropTypes.func.isRequired,
  onCancel: PropTypes.func,
  // A short line beside the buttons: why it can't run, or how many questions.
  aside: PropTypes.string,
};
