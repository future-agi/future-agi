import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import {
  ENV_HUB_ENTRY_STATUS,
  ENV_HUB_REVIEW_DECISION,
  ENV_HUB_REVIEW_STATUS,
  useReviewEnvHubSubmission,
} from "src/api/env-hub/moderation";
import { ENV_HUB_CERTIFICATION_STATUS } from "src/api/env-hub/submissions";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";

const MAX_REVIEW_NOTE_CHARS = 2000;

const REVIEW_STATUS_META = Object.freeze({
  [ENV_HUB_REVIEW_STATUS.NONE]: Object.freeze({
    label: "Not in review",
    badgeStatus: "not_started",
    role: "neutral",
  }),
  [ENV_HUB_REVIEW_STATUS.PENDING]: Object.freeze({
    label: "Pending review",
    badgeStatus: "awaiting_approval",
    role: "warning",
  }),
  [ENV_HUB_REVIEW_STATUS.APPROVED]: Object.freeze({
    label: "Approved",
    badgeStatus: "approved",
    role: "success",
  }),
  [ENV_HUB_REVIEW_STATUS.REJECTED]: Object.freeze({
    label: "Rejected",
    badgeStatus: "failed",
    role: "danger",
  }),
});

const DEFAULT_REVIEW_STATUS_META =
  REVIEW_STATUS_META[ENV_HUB_REVIEW_STATUS.NONE];

export default function ReviewPanel({
  submission,
  communityHubEnabled = false,
  canReview = false,
  onReviewed = null,
}) {
  const reviewMutation = useReviewEnvHubSubmission();
  const [note, setNote] = useState("");
  const [noteError, setNoteError] = useState("");
  const [submitError, setSubmitError] = useState(null);
  const [pendingDecision, setPendingDecision] = useState(null);
  const [lastResult, setLastResult] = useState(null);

  const submissionId = submission?.id || "";

  useEffect(() => {
    setNote("");
    setNoteError("");
    setSubmitError(null);
    setPendingDecision(null);
    setLastResult(null);
  }, [submissionId]);

  if (!communityHubEnabled || !canReview || !submission) {
    return null;
  }

  const effectiveReviewStatus =
    submission.review_status &&
    submission.review_status !== ENV_HUB_REVIEW_STATUS.PENDING
      ? submission.review_status
      : lastResult?.review_status ||
        submission.review_status ||
        ENV_HUB_REVIEW_STATUS.NONE;
  const effectiveReviewedAt =
    submission.reviewed_at || lastResult?.reviewed_at || null;
  const effectiveReviewNote =
    submission.review_note || lastResult?.review_note || "";

  const statusMeta =
    REVIEW_STATUS_META[effectiveReviewStatus] || DEFAULT_REVIEW_STATUS_META;
  const isCertified =
    submission.certification_status === ENV_HUB_CERTIFICATION_STATUS.CERTIFIED;
  const isRemoved = submission.entry_status === ENV_HUB_ENTRY_STATUS.REMOVED;
  const isQuarantined =
    submission.entry_status === ENV_HUB_ENTRY_STATUS.QUARANTINED;
  const canDecide =
    isCertified &&
    effectiveReviewStatus === ENV_HUB_REVIEW_STATUS.PENDING &&
    !isRemoved;

  const submitDecision = async (decision) => {
    if (reviewMutation.isPending) return;
    const trimmedNote = note.trim();
    if (decision === ENV_HUB_REVIEW_DECISION.REJECT && !trimmedNote) {
      setNoteError("A review note is required when rejecting a submission.");
      return;
    }

    setNoteError("");
    setSubmitError(null);
    setPendingDecision(decision);
    try {
      const result = await reviewMutation.mutateAsync({
        submissionId: submission.id,
        decision,
        note: trimmedNote,
      });
      setLastResult(result);
      setNote("");
      onReviewed?.(result);
    } catch (requestError) {
      setSubmitError(requestError);
    } finally {
      setPendingDecision(null);
    }
  };

  return (
    <Section
      variant="panel"
      title="Maintainer review"
      description="Inspect static checks, certification checks, and licences before approving or rejecting this community submission."
      data-testid="maintainer-review-panel"
      actions={
        <StatusBadge
          status={statusMeta.badgeStatus}
          role={statusMeta.role}
          label={statusMeta.label}
          variant="badge"
          data-testid="review-status-badge"
        />
      }
    >
      <Stack spacing={1.5}>
        {effectiveReviewedAt && (
          <Typography
            data-testid="review-reviewed-at"
            sx={{
              typography: "s3",
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`Reviewed at: ${effectiveReviewedAt}`}
          </Typography>
        )}

        {effectiveReviewNote && (
          <Box>
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: "text.secondary",
              }}
            >
              Recorded review note (maintainer view)
            </Typography>
            <Typography
              data-testid="review-recorded-note"
              sx={{
                typography: "s1",
                color: "text.primary",
                mt: 0.25,
                overflowWrap: "anywhere",
              }}
            >
              {effectiveReviewNote}
            </Typography>
          </Box>
        )}

        {lastResult && (
          <Alert
            severity={
              lastResult.decision === ENV_HUB_REVIEW_DECISION.APPROVE
                ? "success"
                : "error"
            }
            data-testid="review-action-success"
          >
            <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
              {lastResult.decision === ENV_HUB_REVIEW_DECISION.APPROVE
                ? `Approved ${lastResult.ref} v${lastResult.version} for public listing.`
                : `Rejected ${lastResult.ref} v${lastResult.version}.`}
            </Typography>
          </Alert>
        )}

        {submitError && (
          <Alert severity="error" data-testid="review-action-error">
            <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
              {errorMessage(submitError)}
            </Typography>
          </Alert>
        )}

        {canDecide ? (
          <Stack spacing={1.5}>
            {isQuarantined && (
              <Alert severity="warning">
                <Typography sx={{ typography: "s3" }}>
                  This entry is quarantined. Restore it before approving, or
                  reject this submission with a note.
                </Typography>
              </Alert>
            )}

            <TextField
              id="maintainer-review-note"
              label="Review note"
              size="small"
              fullWidth
              multiline
              minRows={2}
              value={note}
              disabled={reviewMutation.isPending}
              error={Boolean(noteError)}
              helperText={
                noteError ||
                "Optional when approving. Required when rejecting this submission."
              }
              inputProps={{
                "data-testid": "review-note-input",
                maxLength: MAX_REVIEW_NOTE_CHARS,
              }}
              onChange={(event) => {
                setNote(event.target.value);
                if (noteError) setNoteError("");
              }}
            />

            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              flexWrap="wrap"
              useFlexGap
            >
              <Button
                size="small"
                variant="contained"
                color="primary"
                data-testid="review-approve-button"
                disabled={reviewMutation.isPending || isQuarantined}
                startIcon={
                  pendingDecision === ENV_HUB_REVIEW_DECISION.APPROVE ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : (
                    <Iconify icon="solar:check-circle-linear" width={15} />
                  )
                }
                onClick={() => submitDecision(ENV_HUB_REVIEW_DECISION.APPROVE)}
              >
                {pendingDecision === ENV_HUB_REVIEW_DECISION.APPROVE
                  ? "Approving…"
                  : "Approve"}
              </Button>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                data-testid="review-reject-button"
                disabled={reviewMutation.isPending}
                startIcon={
                  pendingDecision === ENV_HUB_REVIEW_DECISION.REJECT ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : (
                    <Iconify icon="solar:close-circle-linear" width={15} />
                  )
                }
                onClick={() => submitDecision(ENV_HUB_REVIEW_DECISION.REJECT)}
                sx={{ borderColor: "divider" }}
              >
                {pendingDecision === ENV_HUB_REVIEW_DECISION.REJECT
                  ? "Rejecting…"
                  : "Reject"}
              </Button>
            </Stack>
          </Stack>
        ) : (
          !isCertified &&
          effectiveReviewStatus === ENV_HUB_REVIEW_STATUS.PENDING && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Review actions become available once all certification checks pass.
            </Typography>
          )
        )}
      </Stack>
    </Section>
  );
}

ReviewPanel.propTypes = {
  submission: PropTypes.shape({
    id: PropTypes.string.isRequired,
    ref: PropTypes.string,
    version: PropTypes.string,
    certification_status: PropTypes.string,
    entry_status: PropTypes.string,
    review_status: PropTypes.string,
    reviewed_at: PropTypes.string,
    review_note: PropTypes.string,
  }),
  communityHubEnabled: PropTypes.bool,
  canReview: PropTypes.bool,
  onReviewed: PropTypes.func,
};
