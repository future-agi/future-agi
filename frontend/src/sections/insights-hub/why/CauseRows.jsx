import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Chip,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { PairedBars } from "./ChipPopover";
import PromptDiff from "./PromptDiff";
import { LANE_ICON, formatPart, sourceTip } from "./whyApi";

// One row per measured part under the waterfall: the change's icon and
// name, "Part cause" when it is not the cause, the points it explains (the
// waterfall's rounded value) and the two groups on the same days. The
// name's tooltip says which source it came from and when it landed; the
// name takes the focus, so the keyboard reaches it too. A prompt change
// with a saved diff opens to its old → new lines from its name.

// The design system's focus ring.
const focusRing = {
  "&.Mui-focusVisible, &:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

// A part that pulls the way of the whole change follows whether the change
// is for the worse; a part pulling the other way gets the other colour.
function pointsColor(shown, delta, worse) {
  if (worse === null || !shown) return "text.primary";
  const bad = shown * delta > 0 ? worse : !worse;
  return bad ? "status.danger.fg" : "status.success.fg";
}

function CauseRow({ row, unit, digits, delta, worse }) {
  const [open, setOpen] = useState(false);
  const diffId = useId();
  const expandable = row.diff.length > 0;
  const lane = row.lanes[0];
  const tip = sourceTip(row.lanes, row.at);
  const name = (
    <Typography
      variant="s1"
      component="span"
      noWrap
      sx={{ fontWeight: 500, minWidth: 0 }}
    >
      {row.label}
    </Typography>
  );
  return (
    <Box
      data-testid="why-cause-row"
      data-event={row.eventId ?? undefined}
      sx={{ borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1.5}
        sx={{ minHeight: 40, py: 0.75 }}
      >
        <Iconify
          icon={LANE_ICON[lane] ?? "solar:info-circle-linear"}
          width={16}
          aria-hidden
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Tooltip
          title={tip}
          describeChild
          disableHoverListener={!tip}
          disableFocusListener={!tip}
          arrow
        >
          {expandable ? (
            <ButtonBase
              aria-expanded={open}
              aria-controls={open ? diffId : undefined}
              aria-label={`${row.label}, what changed in the prompt`}
              data-testid="why-cause-name"
              onClick={() => setOpen((value) => !value)}
              sx={{
                gap: 0.5,
                minWidth: 0,
                px: 0.5,
                mx: -0.5,
                borderRadius: "4px",
                "&:hover": { bgcolor: "action.hover" },
                ...focusRing,
              }}
            >
              {name}
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={16}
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
              data-testid="why-cause-name"
              sx={{
                display: "flex",
                minWidth: 0,
                borderRadius: "4px",
                ...focusRing,
              }}
            >
              {name}
            </Box>
          )}
        </Tooltip>
        {!row.cause && (
          <Chip size="small" variant="outlined" label="Part cause" />
        )}
        <Typography
          variant="s1"
          data-testid="why-cause-points"
          sx={{
            fontWeight: 600,
            fontVariantNumeric: "tabular-nums",
            color: pointsColor(row.shown, delta, worse),
            flexShrink: 0,
          }}
        >
          {formatPart(row.shown, unit, digits, true)}
        </Typography>
        <Box sx={{ flex: 1 }} />
        {row.comparison && (
          <PairedBars
            lane={lane}
            label={row.label}
            comparison={row.comparison}
            unit={unit}
            width={200}
            compact
          />
        )}
      </Stack>
      {expandable && open && (
        <Box id={diffId} sx={{ pl: 3.5, pb: 1.5 }}>
          <PromptDiff lines={row.diff} />
        </Box>
      )}
    </Box>
  );
}

CauseRow.propTypes = {
  row: PropTypes.object.isRequired,
  unit: PropTypes.string,
  digits: PropTypes.number,
  delta: PropTypes.number,
  worse: PropTypes.bool,
};

export default function CauseRows({
  rows,
  unit = "",
  digits = 0,
  delta = 0,
  worse = null,
}) {
  if (!rows.length) return null;
  return (
    <Box data-testid="why-cause-rows" sx={{ mt: 2 }}>
      {rows.map((row) => (
        <CauseRow
          key={row.key}
          row={row}
          unit={unit}
          digits={digits}
          delta={delta}
          worse={worse}
        />
      ))}
    </Box>
  );
}

CauseRows.propTypes = {
  /** causeRows(result, model). */
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      lanes: PropTypes.arrayOf(PropTypes.string).isRequired,
      at: PropTypes.string,
      shown: PropTypes.number,
      cause: PropTypes.bool,
      diff: PropTypes.array.isRequired,
    }),
  ).isRequired,
  unit: PropTypes.string,
  /** The waterfall's partDecimals, so the points match its bars. */
  digits: PropTypes.number,
  /** The whole change, which way the parts pull. */
  delta: PropTypes.number,
  worse: PropTypes.bool,
};
