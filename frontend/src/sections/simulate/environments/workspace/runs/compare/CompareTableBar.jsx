import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  ButtonBase,
  FormControlLabel,
  Menu,
  MenuItem,
  Stack,
  Switch,
} from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { COMPARE_COPY } from "../../workspace.constants";
import { compareRunName } from "./compareCells";

/**
 * The comparison table's bar: how many changed against the baseline and which
 * run's figures the table shows (Numbers for), then the result chips and Show
 * diff.
 */
export default function CompareTableBar({
  runs,
  baselineRun = null,
  changedCount = null,
  numbersForId = null,
  onNumbersFor,
  chips,
  showDiff,
  onShowDiff,
  disabled = false,
}) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      spacing={2}
      sx={{
        px: 1.5,
        py: 0.75,
        minHeight: 44,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        {baselineRun && changedCount != null ? (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ typography: "s2", color: "text.secondary" }}
          >
            <span>
              {`${COMPARE_COPY.changedVs(changedCount, compareRunName(baselineRun))} · ${COMPARE_COPY.numbersFor}`}
            </span>
            <ButtonBase
              aria-haspopup="menu"
              aria-label={COMPARE_COPY.numbersFor}
              onClick={(e) => setAnchor(e.currentTarget)}
              sx={{
                gap: 0.25,
                typography: "s2",
                fontWeight: "fontWeightSemiBold",
                color: "text.primary",
                borderRadius: 0.5,
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                },
              }}
            >
              {compareRunName(runs.find((run) => run.id === numbersForId))}
              <Iconify icon="solar:alt-arrow-down-linear" width={12} />
            </ButtonBase>
            <Menu
              anchorEl={anchor}
              open={!!anchor}
              onClose={() => setAnchor(null)}
            >
              {runs.map((run) => (
                <MenuItem
                  key={run.id}
                  selected={run.id === numbersForId}
                  onClick={() => {
                    onNumbersFor(run.id);
                    setAnchor(null);
                  }}
                >
                  {compareRunName(run)}
                </MenuItem>
              ))}
            </Menu>
            {numbersForId !== baselineRun.id && (
              <span>{COMPARE_COPY.vsRun(compareRunName(baselineRun))}</span>
            )}
          </Stack>
        ) : (
          COMPARE_COPY.tableTitle
        )}
      </Box>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {chips}
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={showDiff}
                disabled={disabled}
                onChange={(e) => onShowDiff(e.target.checked)}
              />
            }
            label={COMPARE_COPY.showDiff}
            sx={{ mr: 0, ".MuiFormControlLabel-label": { typography: "s2" } }}
          />
          <CustomTooltip
            show
            arrow
            size="small"
            title={COMPARE_COPY.showDiffHint}
          >
            <Box sx={{ display: "flex", color: "text.subtitle" }}>
              <Iconify icon="solar:info-circle-linear" width={14} />
            </Box>
          </CustomTooltip>
        </Stack>
      </Stack>
    </Stack>
  );
}
CompareTableBar.propTypes = {
  runs: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      ordinal: PropTypes.number,
      checkLabel: PropTypes.string,
    }),
  ).isRequired,
  baselineRun: PropTypes.shape({
    id: PropTypes.string,
    ordinal: PropTypes.number,
    checkLabel: PropTypes.string,
  }),
  changedCount: PropTypes.number,
  numbersForId: PropTypes.string,
  onNumbersFor: PropTypes.func.isRequired,
  // The result chips, as the page wires them.
  chips: PropTypes.node,
  showDiff: PropTypes.bool.isRequired,
  // While the comparison loads.
  disabled: PropTypes.bool,
  onShowDiff: PropTypes.func.isRequired,
};
