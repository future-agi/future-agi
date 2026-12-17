import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { unsavedNote } from "./workspace.constants";

// A rail tab's or second-row view's label: its name, an optional item count, and — when the tab owns a
// blocking setup gap — an amber attention dot. The count is hidden while the
// builder is streaming (the parent passes a null count), and a zero count never
// shows a badge.
export default function WorkspaceTabLabel({
  label,
  count,
  unsaved = 0,
  gaps,
  small = false,
  live = false,
}) {
  const hasGaps = gaps && gaps.length > 0;

  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
      <Typography
        component="span"
        sx={{
          typography: small ? "s3" : "s1",
          ...(small && { fontWeight: "inherit" }),
          color: "inherit",
        }}
      >
        {label}
      </Typography>
      {live && (
        <Box
          role="img"
          aria-label="Training run live"
          sx={{
            width: 6,
            height: 6,
            borderRadius: "50%",
            flexShrink: 0,
            bgcolor: "status.success.fg",
          }}
        />
      )}
      {count != null && count > 0 && (
        <Typography
          component="span"
          sx={{
            typography: "s3",
            color: "text.subtitle",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {count}
          {unsavedNote(unsaved)}
        </Typography>
      )}
      {hasGaps && (
        // An amber attention dot, not a number — a setup gap is a "needs input"
        // signal, and rendering it as a count read as an item count next to the
        // real count badges.
        <Box
          sx={{
            width: 7,
            height: 7,
            borderRadius: "50%",
            flexShrink: 0,
            bgcolor: "status.warning.solid",
          }}
        />
      )}
    </Stack>
  );
}

WorkspaceTabLabel.propTypes = {
  label: PropTypes.string.isRequired,
  count: PropTypes.number,
  // Scenarios waiting unsaved beyond the saved count.
  unsaved: PropTypes.number,
  // The smaller type of a group's second row.
  small: PropTypes.bool,
  // Something is running here now (a training run): a green dot before the count.
  live: PropTypes.bool,
  gaps: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, title: PropTypes.string }),
  ),
};
