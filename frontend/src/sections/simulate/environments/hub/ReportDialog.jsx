import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import {
  ENV_HUB_MODERATION_CATEGORY_OPTIONS,
  normalizeEnvHubHandle,
  useReportEnvHubEntry,
} from "src/api/env-hub/moderation";
import { httpStatusCode } from "src/api/env-hub/submissions";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";

const MAX_REPORT_NOTE_CHARS = 2000;

function resolveReportErrorMessage(requestError) {
  const status = httpStatusCode(requestError);
  const message = errorMessage(requestError, "");
  if (status === 429) {
    return message || "Too many reports submitted. Please wait and try again.";
  }
  return message || "Could not submit your report. Please try again.";
}

export default function ReportDialog({
  open,
  onClose,
  handle,
  name,
  entryRef = "",
  title = "",
  onReported = null,
}) {
  const reportMutation = useReportEnvHubEntry();
  const [category, setCategory] = useState("");
  const [note, setNote] = useState("");
  const [categoryError, setCategoryError] = useState("");
  const [submitError, setSubmitError] = useState(null);
  const [submitted, setSubmitted] = useState(false);

  useEffect(() => {
    if (!open) return;
    setCategory("");
    setNote("");
    setCategoryError("");
    setSubmitError(null);
    setSubmitted(false);
  }, [open, handle, name]);

  const normalizedHandle = normalizeEnvHubHandle(handle);
  const displayRef = entryRef || `@${normalizedHandle}/${name}`;
  const isPending = reportMutation.isPending;

  const handleClose = () => {
    if (isPending) return;
    onClose();
  };

  const handleSubmit = async (event) => {
    if (event?.preventDefault) event.preventDefault();
    if (isPending) return;
    if (!category) {
      setCategoryError("Select a category before submitting.");
      return;
    }

    setCategoryError("");
    setSubmitError(null);
    try {
      const result = await reportMutation.mutateAsync({
        handle: normalizedHandle,
        name,
        category,
        note: note.trim(),
      });
      setSubmitted(true);
      onReported?.(result);
    } catch (requestError) {
      setSubmitError(requestError);
    }
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      disableEscapeKeyDown={isPending}
      fullWidth
      maxWidth="sm"
      data-testid="report-dialog"
    >
      <DialogTitle>
        <Typography component="span" sx={{ typography: "m3", fontWeight: 600 }}>
          Report environment
        </Typography>
      </DialogTitle>

      <DialogContent dividers>
        {submitted ? (
          <Alert severity="success" data-testid="report-success">
            <Stack spacing={0.5}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                Report submitted
              </Typography>
              <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                {`Your report for ${displayRef} has been recorded for Hub maintainers to review.`}
              </Typography>
            </Stack>
          </Alert>
        ) : (
          <Box component="form" onSubmit={handleSubmit} noValidate>
            <Stack spacing={2}>
              <Box>
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: 500,
                    color: "text.primary",
                    overflowWrap: "anywhere",
                  }}
                >
                  {title ? `${title} (${displayRef})` : displayRef}
                </Typography>
                <Typography
                  sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
                >
                  Tell Hub maintainers why this environment needs attention.
                  Your details are private and never shown publicly.
                </Typography>
              </Box>

              <TextField
                id="report-category"
                select
                required
                size="small"
                fullWidth
                label="Category"
                value={category}
                disabled={isPending}
                error={Boolean(categoryError)}
                helperText={
                  categoryError ||
                  "Select the category that best matches the issue."
                }
                SelectProps={{
                  SelectDisplayProps: {
                    "data-testid": "report-category-select",
                  },
                }}
                onChange={(event) => {
                  setCategory(event.target.value);
                  if (categoryError) setCategoryError("");
                }}
              >
                {ENV_HUB_MODERATION_CATEGORY_OPTIONS.map((option) => (
                  <MenuItem key={option.value} value={option.value}>
                    {option.label}
                  </MenuItem>
                ))}
              </TextField>

              <TextField
                id="report-note"
                size="small"
                fullWidth
                multiline
                minRows={3}
                label="Details (optional)"
                value={note}
                disabled={isPending}
                helperText="Private context for Hub maintainers. Never shown publicly."
                inputProps={{
                  "data-testid": "report-note-input",
                  maxLength: MAX_REPORT_NOTE_CHARS,
                }}
                onChange={(event) => setNote(event.target.value)}
              />

              {submitError && (
                <Alert severity="error" data-testid="report-error">
                  <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                    {resolveReportErrorMessage(submitError)}
                  </Typography>
                </Alert>
              )}
            </Stack>
          </Box>
        )}
      </DialogContent>

      <DialogActions>
        {submitted ? (
          <Button
            size="small"
            variant="contained"
            color="primary"
            data-testid="report-done-button"
            onClick={handleClose}
          >
            Done
          </Button>
        ) : (
          <>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={isPending}
              onClick={handleClose}
            >
              Cancel
            </Button>
            <Button
              size="small"
              variant="contained"
              color="primary"
              data-testid="report-submit-button"
              disabled={isPending}
              startIcon={
                isPending ? (
                  <CircularProgress size={14} color="inherit" />
                ) : undefined
              }
              onClick={handleSubmit}
            >
              {isPending ? "Submitting…" : "Submit report"}
            </Button>
          </>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

ReportDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  handle: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  entryRef: PropTypes.string,
  title: PropTypes.string,
  onReported: PropTypes.func,
};
