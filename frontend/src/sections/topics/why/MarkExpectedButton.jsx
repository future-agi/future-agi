import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { markExpected } from "./whyApi";

// "Mark as expected": records the change the explanation found as one the
// team meant to make. Every chart of the number notes it as a break, and
// the alerts that watch the number for a change (a topic's drop alert, an
// eval monitor on a change) skip that step. Once marked it stays a disabled
// "Marked".

const MARK_TIP =
  "Notes on every chart of this number that the change was expected, and alerts skip this step.";
const VIEWER_CANT_MARK = "Viewers can read this but can't mark it.";

/**
 * What the toast says once marked, as the design words it: 'Marked as
 * expected. Every Tone chart now shows a "Tone v4" break, and alerts skip
 * this step.', or with no number or change to name, that alerts skip it.
 */
export function markedToast(measure, change) {
  const named = (text) => typeof text === "string" && text.trim() !== "";
  if (!named(measure) || !named(change)) {
    return "Marked as expected. Alerts skip this change.";
  }
  return `Marked as expected. Every ${measure.trim()} chart now shows a "${change.trim()}" break, and alerts skip this step.`;
}

export default function MarkExpectedButton({
  explanationId,
  marked,
  onMarked,
  measure = "",
  change = "",
}) {
  const canEdit = useCanStartRuns();
  const [busy, setBusy] = useState(false);
  // False once the user has moved on from this explanation.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  if (marked) {
    return (
      <Button
        size="small"
        variant="contained"
        color="primary"
        disabled
        startIcon={<Iconify icon="solar:check-circle-linear" width={16} />}
      >
        Marked
      </Button>
    );
  }

  const mark = async () => {
    setBusy(true);
    try {
      await markExpected(explanationId);
      onMarked();
      if (mountedRef.current) {
        // What follows from it: the charts' break and the alerts' skip.
        enqueueSnackbar(markedToast(measure, change), { variant: "success" });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't mark this change." }),
        { variant: "error" },
      );
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  return (
    <Tooltip title={canEdit ? MARK_TIP : VIEWER_CANT_MARK} describeChild>
      {/* Focusable, so the reason shows from the keyboard too. */}
      <Box component="span" tabIndex={canEdit ? undefined : 0}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canEdit || busy}
          onClick={mark}
        >
          Mark as expected
        </Button>
      </Box>
    </Tooltip>
  );
}

MarkExpectedButton.propTypes = {
  explanationId: PropTypes.string.isRequired,
  /** Whether the change is already marked. */
  marked: PropTypes.bool.isRequired,
  /** Called once the change is marked. */
  onMarked: PropTypes.func.isRequired,
  /** The number's name, for the toast: "Resolution rate". */
  measure: PropTypes.string,
  /** The change's name, for the toast: "Prompt v2.4". */
  change: PropTypes.string,
};
