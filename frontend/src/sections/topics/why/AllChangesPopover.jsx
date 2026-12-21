import React, { useId } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  IconButton,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { ALL_CHANGES_DAYS, changeDetails } from "./whatChanged";
import { LANE_ICON, windowText } from "./whyApi";

// "All changes": every change of the last two weeks in a popover, each with
// its lane, its day and the role the explanation that names it gave it. The
// What changed list opens it from its count and its ⋯ menu; an explanation
// opens it from the right end of its chart's marker row. A row opens the
// cause row it is on this page (`onFocusRow`), else the explanation that
// names it, else says what the change is in a toast, as the design does.
// Its title names its span ("Last 14 days"), so it is not read as the week
// or as a card's days, and the days it covers sit under it.

const FALLBACK_ICON = "solar:notes-linear";
const WEEKLY_ORIGIN = { from: "weekly-changes" };

// Two lines, as the design's row: the lane icon, the whole name (wrapped,
// never cut to a few letters) and the day on the first; the lane and role
// under the name on the second.
const rowSx = {
  display: "grid",
  gridTemplateColumns: "16px minmax(0, 1fr) auto",
  alignItems: "start",
  columnGap: 1,
  rowGap: 0.25,
  width: "100%",
  px: 1,
  py: 0.75,
  mx: -1,
  border: 0,
  borderRadius: 1,
  bgcolor: "transparent",
  color: "text.primary",
  font: "inherit",
  textAlign: "left",
  textDecoration: "none",
  cursor: "pointer",
  "&:hover": { bgcolor: "action.hover" },
  "&:focus-visible": { outline: "2px solid", outlineColor: "border.focus" },
};

// One change: its lane's icon, its name, its day, then its lane and role.
function AllChangesRow({
  change,
  observeId,
  onClose,
  linkState = null,
  onFocusRow = null,
}) {
  const role = [change.laneLabel, change.role].filter(Boolean).join(" · ");
  const focusable = Boolean(onFocusRow?.canFocus(change));
  const linked = !focusable && Boolean(change.explanationId);
  let action;
  if (focusable) {
    action = {
      component: "button",
      type: "button",
      onClick: () => {
        onClose();
        onFocusRow.focus(change);
      },
    };
  } else if (linked) {
    action = {
      component: RouterLink,
      state: linkState?.(change.explanationId) ?? WEEKLY_ORIGIN,
      to: paths.dashboard.insightsHub.why(observeId, change.explanationId),
      onClick: onClose,
    };
  } else {
    action = {
      component: "button",
      type: "button",
      onClick: () =>
        enqueueSnackbar(changeDetails(change), { variant: "info" }),
    };
  }
  // What the change is in full (its whole name, time, lane and where it was
  // read), on hover, as the design's row tip.
  const details = changeDetails(change);
  return (
    <Box component="li" sx={{ listStyle: "none" }}>
      <Tooltip
        title={details ? <span>{details}</span> : ""}
        placement="left"
        describeChild
      >
        <Box {...action} data-testid="why-all-changes-row" sx={rowSx}>
          <Iconify
            icon={LANE_ICON[change.lane] ?? FALLBACK_ICON}
            width={13}
            sx={{ mt: 0.25, color: "text.secondary" }}
          />
          <Typography
            variant="s1"
            data-testid="why-all-changes-name"
            sx={{ minWidth: 0, overflowWrap: "anywhere" }}
          >
            {change.label}
          </Typography>
          <Typography
            variant="s3"
            noWrap
            sx={{
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {change.day ?? ""}
          </Typography>
          {role && (
            <Typography
              variant="s3"
              data-testid="why-all-changes-role"
              sx={{
                gridColumn: "2 / 4",
                color: change.lead ? "text.primary" : "text.tertiary",
                fontWeight: change.lead ? 500 : 400,
              }}
            >
              {role}
            </Typography>
          )}
        </Box>
      </Tooltip>
    </Box>
  );
}

AllChangesRow.propTypes = {
  change: PropTypes.object.isRequired,
  observeId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  linkState: PropTypes.func,
  onFocusRow: PropTypes.shape({
    canFocus: PropTypes.func.isRequired,
    focus: PropTypes.func.isRequired,
  }),
};

/** Every change of the last two weeks; open while `anchorEl` is set. */
export default function AllChangesPopover({
  changes,
  range,
  observeId,
  anchorEl,
  onClose,
  linkState = null,
  onFocusRow = null,
  align = "right",
}) {
  const titleId = useId();
  const days = windowText(range);
  return (
    <Popover
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: align }}
      transformOrigin={{ vertical: "top", horizontal: align }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-labelledby": titleId,
          sx: { width: 340, p: 1.5 },
        },
      }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1} sx={{ mb: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography id={titleId} variant="m3" component="div" noWrap>
            {`All changes · Last ${ALL_CHANGES_DAYS} days`}
          </Typography>
          {days && (
            <Typography
              variant="s3"
              component="div"
              data-testid="why-all-changes-days"
              sx={{
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {days}
            </Typography>
          )}
        </Box>
        <IconButton size="small" aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={14} />
        </IconButton>
      </Stack>
      <Box
        component="ul"
        sx={{ m: 0, p: 0, maxHeight: 360, overflowY: "auto" }}
      >
        {changes.map((change) => (
          <AllChangesRow
            key={change.id}
            change={change}
            observeId={observeId}
            onClose={onClose}
            linkState={linkState}
            onFocusRow={onFocusRow}
          />
        ))}
      </Box>
    </Popover>
  );
}

AllChangesPopover.propTypes = {
  changes: PropTypes.array.isRequired,
  range: PropTypes.object,
  observeId: PropTypes.string,
  anchorEl: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  /** The link state for an explanation's id. */
  linkState: PropTypes.func,
  /** `{ canFocus(change), focus(change) }`: a row on this page to open. */
  onFocusRow: PropTypes.shape({
    canFocus: PropTypes.func.isRequired,
    focus: PropTypes.func.isRequired,
  }),
  /** The side the popover lines up with its anchor on. */
  align: PropTypes.oneOf(["left", "right"]),
};
