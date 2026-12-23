import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  ListSubheader,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { UNITS, unitWord } from "src/sections/projects/observePopulation";
import { formatCount } from "./insightsFormat";
import { sampleShareTip } from "./insightsScope";

// The hub's New report sample: one big number ("300 sessions") that opens
// the sizes to read, as the design draws it. Its tooltip says what share of
// the scope that is and how they are picked; `costNote` (a topic's report)
// says beside the label why a report costs more than Topics.

export default function SampleSizePicker({
  value,
  options,
  total,
  isLowerBound = false,
  unit,
  handedOver = false,
  ofTotal,
  costNote,
  disabled = false,
  onChange,
}) {
  const [anchor, setAnchor] = useState(null);
  const labelId = useId();
  const menuId = useId();
  const open = Boolean(anchor);
  const known = Number.isFinite(total) && total > 0;
  // A total still being counted may pass the sample: only a counted one
  // that it covers reads as "all". Rows handed over as a sample of a larger
  // selection (`ofTotal`, a map selection) are never all of it.
  const subset = Number(ofTotal) > (Number(total) || 0);
  const all = known && !isLowerBound && !subset && value >= total;
  // Every row handed over is read when the sample covers them.
  const shown = known && !isLowerBound && value >= total ? total : value;
  const plural = (UNITS[unit] || UNITS.sessions).plural;
  // A disabled button has no tooltip.
  const tip = disabled
    ? ""
    : sampleShareTip({
        sampleSize: value,
        total,
        isLowerBound,
        handedOver,
        ofTotal,
      });
  return (
    <Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, mb: 0.5 }}>
        <Typography
          id={labelId}
          variant="s3"
          component="span"
          sx={{ fontWeight: 500, color: "text.secondary" }}
        >
          Sample
        </Typography>
        {costNote && (
          <CustomTooltip show title={costNote} arrow placement="top">
            <Box
              component="span"
              role="img"
              tabIndex={0}
              aria-label={costNote}
              sx={{
                display: "inline-flex",
                color: "text.disabled",
                borderRadius: "50%",
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              <Iconify icon="solar:info-circle-linear" width={13} />
            </Box>
          </CustomTooltip>
        )}
      </Box>
      <CustomTooltip show describeChild title={tip} arrow placement="bottom">
        <ButtonBase
          aria-label={`Sample size: ${formatCount(shown)} ${unitWord(unit, shown)}`}
          aria-haspopup="menu"
          aria-expanded={open ? "true" : undefined}
          aria-controls={open ? menuId : undefined}
          disabled={disabled}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{
            display: "inline-flex",
            alignItems: "baseline",
            gap: 0.75,
            px: 1,
            py: 0.5,
            ml: -1,
            borderRadius: "6px",
            color: "text.primary",
            "&:hover": { bgcolor: "action.hover" },
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        >
          <Typography
            component="span"
            variant="l3"
            sx={{ fontWeight: 600, fontVariantNumeric: "tabular-nums" }}
          >
            {formatCount(shown)}
          </Typography>
          <Typography component="span" variant="s1" color="text.secondary">
            {`${unitWord(unit, shown)}${all ? " · all" : ""}`}
          </Typography>
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={13}
            sx={{ alignSelf: "center", color: "text.secondary" }}
          />
        </ButtonBase>
      </CustomTooltip>
      <Menu
        id={menuId}
        anchorEl={anchor}
        open={open}
        onClose={() => setAnchor(null)}
        MenuListProps={{ dense: true, "aria-labelledby": labelId }}
        slotProps={{ paper: { sx: { minWidth: 220 } } }}
      >
        <ListSubheader
          disableSticky
          sx={{ typography: "s3", lineHeight: "25px", color: "text.tertiary" }}
        >
          {`How many ${plural} to read (10 to 1,000)`}
        </ListSubheader>
        {options.map((size) => (
          <MenuItem
            key={size}
            selected={size === value}
            onClick={() => {
              setAnchor(null);
              onChange(size);
            }}
            sx={{ gap: 2, justifyContent: "space-between" }}
          >
            <Box component="span" sx={{ fontVariantNumeric: "tabular-nums" }}>
              {formatCount(size)}
            </Box>
            {known && !isLowerBound && !subset && size >= total && (
              <Typography component="span" variant="s3" color="text.tertiary">
                all
              </Typography>
            )}
          </MenuItem>
        ))}
      </Menu>
    </Box>
  );
}

SampleSizePicker.propTypes = {
  value: PropTypes.number.isRequired,
  options: PropTypes.arrayOf(PropTypes.number).isRequired,
  total: PropTypes.number,
  isLowerBound: PropTypes.bool,
  unit: PropTypes.string.isRequired,
  handedOver: PropTypes.bool,
  // How many the handed-over rows were taken from, when they are a sample.
  ofTotal: PropTypes.number,
  costNote: PropTypes.string,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
