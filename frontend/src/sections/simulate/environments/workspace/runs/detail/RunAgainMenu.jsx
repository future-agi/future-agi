import PropTypes from "prop-types";
import { useState } from "react";
import {
  Button,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

import { flakyTrialsOf } from "../../scenarios/trialsLimits";

const itemText = {
  primaryTypographyProps: { typography: "s2", fontWeight: 500 },
  secondaryTypographyProps: {
    typography: "s3",
    color: "text.tertiary",
    sx: { whiteSpace: "normal" },
  },
};

/**
 * Run again, as a menu: the run's failed or flaky scenarios first (the server
 * picks them), then the whole run.
 */
export default function RunAgainMenu({
  executionId,
  finished,
  runTrials,
  disabled,
  onRunAll,
  onRerun,
}) {
  const [anchor, setAnchor] = useState(null);
  const { data: reliability } = useRunReliability(executionId, {
    enabled: finished,
  });
  const counts = reliability?.scenario_result_counts ?? {};
  const flakyTrials = flakyTrialsOf(runTrials);
  const pick = (start) => () => {
    setAnchor(null);
    start();
  };

  return (
    <>
      <Button
        variant="outlined"
        size="small"
        disabled={disabled}
        aria-haspopup="menu"
        aria-expanded={anchor ? "true" : undefined}
        startIcon={<Iconify icon="solar:refresh-linear" width={15} />}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        Run again
      </Button>
      <Menu
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { mt: 0.5, width: 340 } } }}
      >
        {counts.failed > 0 && (
          <MenuItem onClick={pick(() => onRerun("failed", runTrials))}>
            <ListItemIcon>
              <Iconify icon="solar:restart-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              {...itemText}
              primary={`Re-run ${counts.failed} failed`}
              secondary="Only the scenarios that failed"
            />
          </MenuItem>
        )}
        {counts.flaky > 0 && (
          <MenuItem onClick={pick(() => onRerun("flaky", flakyTrials))}>
            <ListItemIcon>
              <Iconify icon="solar:shuffle-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              {...itemText}
              primary={`Re-run ${counts.flaky} flaky · ${flakyTrials} trials`}
              secondary="More trials, so each settles as passed or failed"
            />
          </MenuItem>
        )}
        <MenuItem onClick={pick(onRunAll)}>
          <ListItemIcon>
            <Iconify icon="solar:play-linear" width={16} />
          </ListItemIcon>
          <ListItemText
            {...itemText}
            primary="Run the whole run again"
            secondary="Every scenario, on the versions this run used"
          />
        </MenuItem>
      </Menu>
    </>
  );
}
RunAgainMenu.propTypes = {
  executionId: PropTypes.string,
  finished: PropTypes.bool,
  runTrials: PropTypes.number,
  disabled: PropTypes.bool,
  onRunAll: PropTypes.func.isRequired,
  onRerun: PropTypes.func.isRequired,
};
