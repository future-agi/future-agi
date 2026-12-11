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
  LANE_ICON,
  RECENT_MARKER_DAYS,
  comparedMarkerId,
  explanationRequest,
  formatWhen,
  recentMarkers,
  startExplanation,
  useWhyMarkers,
} from "./whyApi";

// Compare: ask the same question again, this time as the days before a
// release against the days after it. Choosing "Before <release>" starts
// that explanation and opens it. The releases are read only while the menu
// is open.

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
      {query.isError && <MenuItem disabled>Couldn&apos;t load releases</MenuItem>}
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
      <Tooltip title={canRun ? "" : VIEWER_CANT_RUN}>
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box component="span" tabIndex={canRun ? undefined : 0}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canRun || busy}
            aria-haspopup="menu"
            aria-expanded={Boolean(anchorEl)}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
            onClick={(event) => setAnchorEl(event.currentTarget)}
          >
            Compare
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
