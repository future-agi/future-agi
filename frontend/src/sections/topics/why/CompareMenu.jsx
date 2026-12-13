import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import {
  COMPARE_BEFORE_MARKER,
  LANE_ICON,
  RECENT_MARKER_DAYS,
  changeDayWindows,
  comparedMarkerId,
  dayRange,
  explanationRequest,
  formatWhen,
  recentMarkers,
  startExplanation,
  timeOf,
  useWhyMarkers,
} from "./whyApi";

// Compare: ask the same question again, this time as the days before a
// release against the days after it. Choosing "Before <release>" starts
// that explanation and opens it. The releases are read only while the menu
// is open. The button names what the explanation compares now, "Compare
// When it started: Nov 25", and its tooltip the days on either side.

/**
 * A toolbar control's words: its name in the quiet colour, then its value,
 * "Measure Resolution rate". The space between them is real text, so the
 * control is named "Measure Resolution rate", not "MeasureResolution rate".
 */
export function SelectText({ label, value }) {
  return (
    <>
      <Box component="span" sx={{ color: "text.tertiary", flexShrink: 0 }}>
        {label}
      </Box>{" "}
      <Typography
        component="span"
        variant="s1"
        noWrap
        // The value follows its control's colour, so a disabled one reads
        // disabled.
        sx={{ color: "inherit", fontWeight: 500, ml: 0.5, minWidth: 0 }}
      >
        {value}
      </Typography>
    </>
  );
}

SelectText.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
};

const isText = (value) => typeof value === "string" && value.trim() !== "";

// The saved comparison around a release, or null.
function releaseCompare(explanation) {
  const compare = explanation?.request?.compare;
  return compare?.mode === COMPARE_BEFORE_MARKER ? compare : null;
}

// "Nov 18–Dec 1" from the explanation's window, or "". The window's end
// is exclusive, so its last day is the day of the moment before it.
function windowDays(explanation) {
  const window = explanation?.request?.window;
  const end = timeOf(window?.end);
  return dayRange(timeOf(window?.start), end === null ? null : end - 1);
}

/**
 * What the explanation compares, as the Compare button names it: "Before
 * v1.4.2" for a comparison around a release, "When it started: Nov 25" for
 * a change found in the series (the first of the after days), or the
 * window's days when nothing moved.
 */
export function compareValue(explanation) {
  const release = releaseCompare(explanation);
  if (release) {
    return isText(release.name) ? `Before ${release.name}` : "Before a release";
  }
  const windows = changeDayWindows(explanation);
  if (windows) return `When it started: ${windows.after.split("–")[0]}`;
  return windowDays(explanation) || "The whole window";
}

/**
 * The days on either side, for the Compare tooltip: "Changed Nov 24, 22:00
 * UTC · Before Nov 18–24 · After Nov 25–Dec 1", or the whole window when
 * nothing moved.
 */
export function compareTip(explanation) {
  const windows = changeDayWindows(explanation);
  if (!windows) {
    const days = windowDays(explanation);
    return days ? `The whole window, ${days}` : "";
  }
  return [
    windows.from && `Changed ${windows.from}`,
    `Before ${windows.before}`,
    `After ${windows.after}`,
  ]
    .filter(Boolean)
    .join(" · ");
}

function ReleaseList({ anchorEl, projectId, current, onClose, onPick, onAdd }) {
  const query = useWhyMarkers(projectId, { recent: true });
  const markers = recentMarkers(query.data);
  return (
    <Menu
      open
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      MenuListProps={{ "aria-label": "Compare" }}
    >
      <ListSubheader>Before a release</ListSubheader>
      {query.isPending && <MenuItem disabled>Loading releases</MenuItem>}
      {query.isError && (
        <MenuItem disabled>Couldn&apos;t load releases</MenuItem>
      )}
      {query.isSuccess && markers.length === 0 && (
        <MenuItem disabled>
          {`No releases in the last ${RECENT_MARKER_DAYS} days`}
        </MenuItem>
      )}
      {markers.map((marker) => (
        <MenuItem
          key={marker.id}
          selected={marker.id === current}
          onClick={() => onPick(marker)}
        >
          <ListItemText
            primary={`Before ${marker.name}`}
            secondary={formatWhen(marker.at)}
            primaryTypographyProps={{ variant: "s1", noWrap: true }}
            secondaryTypographyProps={{ variant: "s3" }}
          />
        </MenuItem>
      ))}
      {query.isSuccess && markers.length === 0 && (
        <MenuItem onClick={onAdd}>
          <ListItemIcon>
            <Iconify icon={LANE_ICON.agent} width={16} />
          </ListItemIcon>
          Add a release marker
        </MenuItem>
      )}
    </Menu>
  );
}

ReleaseList.propTypes = {
  anchorEl: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  current: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
  onAdd: PropTypes.func.isRequired,
};

export default function CompareMenu({
  explanation,
  projectId,
  onAddMarker,
  busy,
  setBusy,
}) {
  const navigate = useNavigate();
  const canRun = useCanStartRuns();
  const [anchorEl, setAnchorEl] = useState(null);
  const close = () => setAnchorEl(null);
  // False once the user has moved on from this explanation.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const pick = async (marker) => {
    close();
    // One start at a time, Measure's included.
    if (busy) return;
    setBusy(true);
    const stillHere = () => mountedRef.current;
    try {
      const started = await startExplanation(
        explanationRequest(explanation, { markerId: marker.id }),
      );
      if (started?.id && stillHere()) {
        navigate(paths.dashboard.insightsHub.why(projectId, started.id));
      }
    } catch (err) {
      if (!stillHere()) return;
      enqueueSnackbar(
        actionErrorMessage(err, {
          fallback: "Couldn't start this comparison.",
        }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Tooltip
        title={canRun ? compareTip(explanation) : VIEWER_CANT_RUN}
        describeChild
      >
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box
          component="span"
          tabIndex={canRun ? undefined : 0}
          sx={{ maxWidth: "100%" }}
        >
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canRun || busy}
            aria-haspopup="menu"
            aria-expanded={Boolean(anchorEl)}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
            data-testid="why-scope-compare"
            sx={{ maxWidth: "100%" }}
            onClick={(event) => setAnchorEl(event.currentTarget)}
          >
            <SelectText label="Compare" value={compareValue(explanation)} />
          </Button>
        </Box>
      </Tooltip>
      {anchorEl && (
        <ReleaseList
          anchorEl={anchorEl}
          projectId={projectId}
          current={comparedMarkerId(explanation)}
          onClose={close}
          onPick={pick}
          onAdd={() => {
            close();
            onAddMarker?.();
          }}
        />
      )}
    </>
  );
}

CompareMenu.propTypes = {
  /** The saved explanation whose question is asked again. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Opens the "Add a release marker" drawer. */
  onAddMarker: PropTypes.func,
  /** Whether a start from Measure or Compare is still answering. */
  busy: PropTypes.bool.isRequired,
  setBusy: PropTypes.func.isRequired,
};
