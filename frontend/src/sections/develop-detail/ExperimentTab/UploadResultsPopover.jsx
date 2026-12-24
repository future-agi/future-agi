import React from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Popover, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { runProgressOf } from "src/sections/common/Runs/runStatus";
import { waitingPhraseOf } from "src/sections/common/Runs/runLedger";

const capFirst = (t) => t.charAt(0).toUpperCase() + t.slice(1);

/**
 * Popover showing an external run's waiting state and row upload progress.
 */
const UploadResultsPopover = ({ run, anchorEl, onClose }) => {
  const prog = runProgressOf(run);
  const waiting = run.status === "WaitingForResults";
  return (
    <Popover
      open={!!anchorEl}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { width: 520, p: 2, borderRadius: 1 } } }}
    >
      <Stack spacing={1.25}>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="flex-start"
        >
          <Box>
            <Typography typography="m3" fontWeight="fontWeightSemiBold">
              Upload results for {run.label}
            </Typography>
            <Typography typography="s2" color="text.secondary">
              {waiting
                ? `${capFirst(waitingPhraseOf(run))} · ${prog.done}/${prog.total} rows uploaded`
                : `${prog.done}/${prog.total} rows uploaded`}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
      </Stack>
    </Popover>
  );
};

UploadResultsPopover.propTypes = {
  run: PropTypes.object.isRequired,
  anchorEl: PropTypes.any,
  onClose: PropTypes.func.isRequired,
};

export default UploadResultsPopover;
