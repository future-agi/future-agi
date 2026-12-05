import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { PairedBars } from "./ChipPopover";
import { LANE_ICON, STATE, STATE_WORD, sourceTip } from "./whyApi";

// The changes that were checked and are not the cause, one quiet line per
// lane as the strip shows them: the change's icon, its name and "Not it".
// The name's tooltip says which source it came from and when it landed.
// The proof opens from the name: both groups on the same days, greyed, with
// the full names, ranges and how many traces each had in the bars' tooltip.

// The design system's focus ring.
const focusRing = {
  "&.Mui-focusVisible, &:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

function RuledOutRow({ row, unit }) {
  const [open, setOpen] = useState(false);
  const proofId = useId();
  const proof = Boolean(row.comparison);
  const tip = sourceTip([row.lane], row.at);
  const content = (
    <>
      <Typography
        variant="s1"
        component="span"
        noWrap
        sx={{ color: "text.secondary", minWidth: 0 }}
      >
        {row.label}
      </Typography>
      <Typography
        variant="s3"
        component="span"
        sx={{ color: "text.tertiary", flexShrink: 0 }}
      >
        {STATE_WORD[STATE.NOT_IT]}
      </Typography>
    </>
  );
  return (
    <Box data-testid="why-ruled-out-row" data-lane={row.lane}>
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ minHeight: 32 }}
      >
        <Iconify
          icon={LANE_ICON[row.lane] ?? "solar:info-circle-linear"}
          width={14}
          aria-hidden
          sx={{ color: "text.tertiary", flexShrink: 0 }}
        />
        <Tooltip
          title={tip}
          describeChild
          disableHoverListener={!tip}
          disableFocusListener={!tip}
          arrow
        >
          {proof ? (
            <ButtonBase
              aria-expanded={open}
              aria-controls={open ? proofId : undefined}
              aria-label={`${row.label}, ${STATE_WORD[STATE.NOT_IT]}`}
              data-testid="why-ruled-out-name"
              onClick={() => setOpen((value) => !value)}
              sx={{
                gap: 1,
                minWidth: 0,
                px: 0.5,
                mx: -0.5,
                borderRadius: "4px",
                "&:hover": { bgcolor: "action.hover" },
                ...focusRing,
              }}
            >
              {content}
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={14}
                aria-hidden
                sx={{
                  color: "text.tertiary",
                  flexShrink: 0,
                  transform: open ? "rotate(180deg)" : "none",
                }}
              />
            </ButtonBase>
          ) : (
            <Box
              component="span"
              tabIndex={tip ? 0 : undefined}
              data-testid="why-ruled-out-name"
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                minWidth: 0,
                borderRadius: "4px",
                ...focusRing,
              }}
            >
              {content}
            </Box>
          )}
        </Tooltip>
      </Stack>
      {proof && open && (
        <Box id={proofId} sx={{ pl: 2.75, pb: 1 }} data-testid="why-proof">
          <PairedBars
            lane={row.lane}
            label={row.label}
            comparison={row.comparison}
            unit={unit}
            muted
            compact
          />
        </Box>
      )}
    </Box>
  );
}

RuledOutRow.propTypes = {
  row: PropTypes.object.isRequired,
  unit: PropTypes.string,
};

export default function RuledOut({ rows, unit = "" }) {
  if (!rows.length) return null;
  return (
    <Box data-testid="why-ruled-out" sx={{ mt: 2 }}>
      <Typography
        variant="s3"
        component="p"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        {`Checked, not the cause · ${rows.length}`}
      </Typography>
      {rows.map((row) => (
        <RuledOutRow key={row.lane} row={row} unit={unit} />
      ))}
    </Box>
  );
}

RuledOut.propTypes = {
  /** ruledOutRows(result, sources). */
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      lane: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      at: PropTypes.string,
      comparison: PropTypes.object,
    }),
  ).isRequired,
  unit: PropTypes.string,
};
