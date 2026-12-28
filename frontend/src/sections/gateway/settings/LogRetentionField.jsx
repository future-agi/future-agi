import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import { fDate } from "src/utils/format-time";
import { enteredLogDays } from "./logRetention";

const HELPER =
  "Keep forever by default; must cover your longest budget period.";

// The days that gateway logs are kept. Days from before the update delete nothing
// until somebody saves them again, and this says so beside them.
export default function LogRetentionField({
  privacy,
  savedPrivacy = undefined,
  state = undefined,
  canEdit,
  starts = false,
  onChange,
  onStartsChange = undefined,
}) {
  const days = enteredLogDays(privacy);
  const isSaved = days !== null && days === enteredLogDays(savedPrivacy);
  return (
    <Box sx={{ mt: 2 }}>
      <TextField
        size="small"
        type="number"
        label="Request log retention (days)"
        value={days ?? ""}
        disabled={!canEdit}
        inputProps={{ min: 1, max: 36500 }}
        InputLabelProps={{ shrink: true }}
        helperText={
          isSaved && state?.deletes
            ? `Gateway logs older than ${days} days are deleted every night. ${HELPER}`
            : HELPER
        }
        onChange={(event) => {
          if (!canEdit) return;
          const raw = event.target.value;
          const nextRetention = { ...(privacy.retention || {}) };
          delete nextRetention.requestLogDays;
          if (raw === "") {
            nextRetention.request_log_days = null;
          } else {
            const parsed = Number(raw);
            if (!Number.isFinite(parsed)) return;
            nextRetention.request_log_days = parsed;
          }
          onChange({ ...privacy, retention: nextRetention });
        }}
        // Width on the box, so the helper runs its full length.
        sx={{ "& .MuiInputBase-root": { width: 260 } }}
      />
      {isSaved && state?.deletes === false && (
        <Alert severity="info" sx={{ mt: 1.5 }}>
          {`Nothing has been deleted by these ${days} days so far.`}
          {state.oldest_log_at &&
            ` The oldest gateway log is from ${fDate(state.oldest_log_at)}.`}
          {onStartsChange && (
            <Box>
              <FormControlLabel
                // By default the label starts left of the note, and is cut there.
                sx={{ ml: 0, mt: 0.5 }}
                control={
                  <Checkbox
                    size="small"
                    checked={starts}
                    disabled={!canEdit}
                    onChange={(event) => onStartsChange(event.target.checked)}
                  />
                }
                label={`When I save, start deleting logs older than ${days} days`}
              />
            </Box>
          )}
        </Alert>
      )}
    </Box>
  );
}

LogRetentionField.propTypes = {
  privacy: PropTypes.object.isRequired,
  // As the open editor read it, to tell a saved value from an edited one.
  savedPrivacy: PropTypes.object,
  // The server's `log_retention`: {days, deletes, oldest_log_at}.
  state: PropTypes.object,
  canEdit: PropTypes.bool.isRequired,
  starts: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
  onStartsChange: PropTypes.func,
};
