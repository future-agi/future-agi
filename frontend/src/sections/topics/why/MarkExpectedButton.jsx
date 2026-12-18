import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { markExpected } from "./whyApi";

// "Mark as expected": records the change the explanation found as one the
// team meant to make, and the chart notes it. Once marked it stays a
// disabled "Marked".

const MARK_TIP = "Notes on the chart that this change was expected.";
const MARKED_TOAST =
  "Marked as expected. The chart now notes this change as expected.";
const VIEWER_CANT_MARK = "Viewers can read this but can't mark it.";

export default function MarkExpectedButton({
  explanationId,
  marked,
  onMarked,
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
        // What follows from it: the chart notes the change as expected.
        enqueueSnackbar(MARKED_TOAST, { variant: "success" });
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
};
