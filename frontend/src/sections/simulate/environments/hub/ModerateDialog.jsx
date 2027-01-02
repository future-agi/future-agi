import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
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
import Iconify from "src/components/iconify";
import {
  ENV_HUB_COMMUNITY_MODERATION_ACTION,
  ENV_HUB_ENTRY_STATUS,
  ENV_HUB_MODERATION_CATEGORY_OPTIONS,
  normalizeEnvHubHandle,
  useModerateEnvHubEntry,
} from "src/api/env-hub/moderation";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";

const MAX_MODERATION_NOTE_CHARS = 2000;

const MODERATE_STEP = Object.freeze({
  FORM: "form",
  CONFIRM_REMOVE: "confirm_remove",
});

const AVAILABLE_ACTIONS_BY_STATUS = Object.freeze({
  [ENV_HUB_ENTRY_STATUS.LISTED]: Object.freeze([
    ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE,
    ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE,
  ]),
  [ENV_HUB_ENTRY_STATUS.UNLISTED]: Object.freeze([
    ENV_HUB_COMMUNITY_MODERATION_ACTION.RESTORE,
    ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE,
    ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE,
  ]),
  [ENV_HUB_ENTRY_STATUS.QUARANTINED]: Object.freeze([
    ENV_HUB_COMMUNITY_MODERATION_ACTION.RESTORE,
    ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE,
  ]),
  [ENV_HUB_ENTRY_STATUS.REMOVED]: Object.freeze([]),
});

const ACTION_META = Object.freeze({
  [ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE]: Object.freeze({
    label: "Quarantine",
    submitLabel: "Quarantine entry",
    pendingLabel: "Quarantining…",
    description:
      "Temporarily hide this entry from public listings and return a 410 notice with the selected category. Reversible via Restore.",
  }),
  [ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE]: Object.freeze({
    label: "Remove permanently",
    submitLabel: "Continue to confirm",
    pendingLabel: "Removing…",
    description:
      "Permanently remove this entry, return a 410 notice with the selected category, and blocklist all version digests.",
  }),
  [ENV_HUB_COMMUNITY_MODERATION_ACTION.RESTORE]: Object.freeze({
    label: "Restore to catalogue",
    submitLabel: "Restore entry",
    pendingLabel: "Restoring…",
    description:
      "Return this entry to public listed status and clear its moderation notice.",
  }),
});

const PRIVACY_HELPER_TEXT =
  "The category is shown publicly on notices; the note is private and never shown publicly.";

function resolveInitialAction(availableActions, initialAction) {
  if (initialAction && availableActions.includes(initialAction)) {
    return initialAction;
  }
  return availableActions[0] || "";
}

export default function ModerateDialog({
  open,
  onClose,
  handle,
  name,
  entryRef = "",
  title = "",
  entryStatus = ENV_HUB_ENTRY_STATUS.LISTED,
  initialAction = "",
  onModerated = null,
}) {
  const moderateMutation = useModerateEnvHubEntry();
  const availableActions = useMemo(
    () =>
      AVAILABLE_ACTIONS_BY_STATUS[entryStatus] ||
      AVAILABLE_ACTIONS_BY_STATUS[ENV_HUB_ENTRY_STATUS.LISTED],
    [entryStatus],
  );

  const [action, setAction] = useState(() =>
    resolveInitialAction(availableActions, initialAction),
  );
  const [category, setCategory] = useState("");
  const [note, setNote] = useState("");
  const [step, setStep] = useState(MODERATE_STEP.FORM);
  const [categoryError, setCategoryError] = useState("");
  const [noteError, setNoteError] = useState("");
  const [submitError, setSubmitError] = useState(null);

  useEffect(() => {
    if (!open) return;
    setAction(resolveInitialAction(availableActions, initialAction));
    setCategory("");
    setNote("");
    setStep(MODERATE_STEP.FORM);
    setCategoryError("");
    setNoteError("");
    setSubmitError(null);
  }, [open, availableActions, initialAction, handle, name]);

  const normalizedHandle = normalizeEnvHubHandle(handle);
  const displayRef = entryRef || `@${normalizedHandle}/${name}`;
  const effectiveAction = availableActions.includes(action)
    ? action
    : availableActions[0] || "";
  const isRemove =
    effectiveAction === ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE;
  const requiresCategory =
    effectiveAction === ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE ||
    isRemove;
  const actionMeta = ACTION_META[effectiveAction] || null;
  const isPending = moderateMutation.isPending;

  const handleClose = () => {
    if (isPending) return;
    onClose();
  };

  const executeModeration = async () => {
    if (isPending || !effectiveAction) return;
    setSubmitError(null);
    try {
      const result = await moderateMutation.mutateAsync({
        handle: normalizedHandle,
        name,
        action: effectiveAction,
        category: requiresCategory ? category : "",
        note: note.trim(),
      });
      onModerated?.(result);
      onClose();
    } catch (requestError) {
      setSubmitError(requestError);
    }
  };

  const handleFormContinue = (event) => {
    if (event?.preventDefault) event.preventDefault();
    if (isPending || !effectiveAction) return;

    let valid = true;
    if (requiresCategory && !category) {
      setCategoryError("Select a public category.");
      valid = false;
    }
    if (isRemove && !note.trim()) {
      setNoteError("A private moderation note is required to remove an entry.");
      valid = false;
    }
    if (!valid) return;

    setCategoryError("");
    setNoteError("");
    setSubmitError(null);

    if (isRemove) {
      setStep(MODERATE_STEP.CONFIRM_REMOVE);
      return;
    }

    executeModeration();
  };

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      disableEscapeKeyDown={isPending}
      fullWidth
      maxWidth="sm"
      data-testid="moderate-dialog"
    >
      <DialogTitle>
        <Typography component="span" sx={{ typography: "m3", fontWeight: 600 }}>
          {step === MODERATE_STEP.CONFIRM_REMOVE
            ? "Confirm permanent removal"
            : "Moderate environment"}
        </Typography>
      </DialogTitle>

      <DialogContent dividers>
        {availableActions.length === 0 ? (
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            This entry has already been permanently removed and cannot be
            moderated further.
          </Typography>
        ) : step === MODERATE_STEP.CONFIRM_REMOVE ? (
          <Stack spacing={2}>
            <Alert severity="error" data-testid="moderate-remove-confirm-summary">
              <Stack spacing={0.75}>
                <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                  {`Permanently remove ${displayRef}?`}
                </Typography>
                <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                  Removing this entry is permanent and cannot be restored. Every
                  package, archive, environment, and suite digest for its
                  versions will be added to the blocklist so they cannot be
                  re-published.
                </Typography>
                <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                  {`Public notice category: ${category}`}
                </Typography>
                <Typography sx={{ typography: "s3" }}>
                  Your moderation note will be stored privately in the audit log
                  and blocklist and never shown publicly.
                </Typography>
              </Stack>
            </Alert>

            {submitError && (
              <Alert severity="error" data-testid="moderate-error">
                <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                  {errorMessage(submitError)}
                </Typography>
              </Alert>
            )}
          </Stack>
        ) : (
          <Box component="form" onSubmit={handleFormContinue} noValidate>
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
                  data-testid="moderate-privacy-notice"
                  sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
                >
                  {PRIVACY_HELPER_TEXT}
                </Typography>
              </Box>

              <TextField
                id="moderate-action"
                select
                size="small"
                fullWidth
                label="Action"
                value={effectiveAction}
                disabled={isPending}
                helperText={actionMeta?.description}
                SelectProps={{
                  SelectDisplayProps: {
                    "data-testid": "moderate-action-select",
                  },
                }}
                onChange={(event) => {
                  setAction(event.target.value);
                  setCategoryError("");
                  setNoteError("");
                  setSubmitError(null);
                }}
              >
                {availableActions.map((actionValue) => (
                  <MenuItem key={actionValue} value={actionValue}>
                    {ACTION_META[actionValue]?.label || actionValue}
                  </MenuItem>
                ))}
              </TextField>

              {requiresCategory && (
                <TextField
                  id="moderate-category"
                  select
                  required
                  size="small"
                  fullWidth
                  label="Public category"
                  value={category}
                  disabled={isPending}
                  error={Boolean(categoryError)}
                  helperText={
                    categoryError ||
                    "Shown publicly on the 410 notice page and public API response."
                  }
                  SelectProps={{
                    SelectDisplayProps: {
                      "data-testid": "moderate-category-select",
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
              )}

              <TextField
                id="moderate-note"
                size="small"
                fullWidth
                multiline
                minRows={3}
                required={isRemove}
                label={
                  isRemove
                    ? "Private moderation note"
                    : "Private moderation note (optional)"
                }
                value={note}
                disabled={isPending}
                error={Boolean(noteError)}
                helperText={
                  noteError ||
                  (isRemove
                    ? "Required for permanent removal. Stored privately in the audit log and blocklist; never shown publicly."
                    : "Stored privately in the audit log; never shown publicly.")
                }
                inputProps={{
                  "data-testid": "moderate-note-input",
                  maxLength: MAX_MODERATION_NOTE_CHARS,
                }}
                onChange={(event) => {
                  setNote(event.target.value);
                  if (noteError) setNoteError("");
                }}
              />

              {submitError && (
                <Alert severity="error" data-testid="moderate-error">
                  <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                    {errorMessage(submitError)}
                  </Typography>
                </Alert>
              )}
            </Stack>
          </Box>
        )}
      </DialogContent>

      <DialogActions>
        {availableActions.length === 0 ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={handleClose}
          >
            Close
          </Button>
        ) : step === MODERATE_STEP.CONFIRM_REMOVE ? (
          <>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              data-testid="moderate-back-button"
              disabled={isPending}
              startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
              onClick={() => {
                setSubmitError(null);
                setStep(MODERATE_STEP.FORM);
              }}
            >
              Back
            </Button>
            <Button
              size="small"
              variant="contained"
              color="error"
              data-testid="moderate-confirm-remove-button"
              disabled={isPending}
              startIcon={
                isPending ? (
                  <CircularProgress size={14} color="inherit" />
                ) : (
                  <Iconify icon="solar:trash-bin-trash-linear" width={15} />
                )
              }
              onClick={executeModeration}
            >
              {isPending ? "Removing…" : "Confirm removal"}
            </Button>
          </>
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
              data-testid={
                isRemove ? "moderate-continue-button" : "moderate-submit-button"
              }
              disabled={isPending || !effectiveAction}
              startIcon={
                isPending ? (
                  <CircularProgress size={14} color="inherit" />
                ) : undefined
              }
              onClick={handleFormContinue}
            >
              {isPending
                ? actionMeta?.pendingLabel || "Working…"
                : actionMeta?.submitLabel || "Submit"}
            </Button>
          </>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

ModerateDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  handle: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  entryRef: PropTypes.string,
  title: PropTypes.string,
  entryStatus: PropTypes.string,
  initialAction: PropTypes.string,
  onModerated: PropTypes.func,
};
