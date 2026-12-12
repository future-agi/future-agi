import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ProofName from "./ProofName";
import { LANE_WORD, formatAmount, formatValue, gridTones } from "./whyApi";

// Both groups of a change split by the other lane, on the same days: a row
// per prompt version (or model), a column for the traces with the change
// and one for those without. A cell near the worse side is tinted, so a
// reader sees which axis moves the number. A group with too few traces in a
// cell shows a muted dash. Nothing shows without a grid.

const TITLE = "By prompt version and model";
const TIP =
  "Both groups on the same days, split by up to the two most common prompt versions or models they ran on. Traces on any other are in the overall comparison only. A dash: too few traces.";

// The design system's focus ring.
const focusRing = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

const TONES = {
  worse: { bgcolor: "status.danger.bg", color: "status.danger.fg" },
  plain: { bgcolor: "action.hover", color: "text.primary" },
  empty: {
    bgcolor: "transparent",
    color: "text.disabled",
    border: "1px dashed",
    borderColor: "divider",
  },
};

// A worse cell also says so without its colour: a mark at its start, named
// for screen readers.
const worseMark = { display: "flex", mr: "auto", color: "inherit" };

const isCount = (n) => typeof n === "number" && Number.isFinite(n);

// "120 traces · ±3.2 points", or "" with neither.
function cellTip(cell, unit) {
  return [
    isCount(cell.n) ? `${cell.n.toLocaleString("en-US")} traces` : "",
    isCount(cell.ci) ? `±${formatAmount(cell.ci, unit)}` : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

function GridCell({ cell, tone, unit }) {
  const tip = cell ? cellTip(cell, unit) : "";
  const box = (
    <Box
      role="cell"
      data-testid="why-grid-cell"
      data-tone={tone}
      tabIndex={tip ? 0 : undefined}
      aria-label={cell ? undefined : "Too few traces"}
      sx={{
        height: 28,
        px: 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "flex-end",
        borderRadius: "4px",
        ...TONES[tone],
        ...focusRing,
      }}
    >
      {tone === "worse" && (
        <Box component="span" role="img" aria-label="Worse" sx={worseMark}>
          <Iconify icon="solar:danger-triangle-linear" width={12} aria-hidden />
        </Box>
      )}
      <Typography
        variant="s3"
        component="span"
        sx={{ color: "inherit", fontVariantNumeric: "tabular-nums" }}
      >
        {cell ? formatValue(cell.value, unit) : "–"}
      </Typography>
    </Box>
  );
  if (!tip) return box;
  return (
    <Tooltip title={tip} describeChild arrow>
      {box}
    </Tooltip>
  );
}

GridCell.propTypes = {
  cell: PropTypes.shape({
    value: PropTypes.number.isRequired,
    n: PropTypes.number,
    ci: PropTypes.number,
  }),
  tone: PropTypes.oneOf(["worse", "plain", "empty"]).isRequired,
  unit: PropTypes.string,
};

function Head({ children, role, align = "right" }) {
  return (
    <Typography
      variant="s3"
      role={role}
      sx={{ color: "text.tertiary", textAlign: align, minWidth: 0 }}
    >
      {children}
    </Typography>
  );
}

Head.propTypes = {
  children: PropTypes.node,
  role: PropTypes.string.isRequired,
  align: PropTypes.string,
};

export default function InteractionGrid({
  grid,
  unit = "",
  lowerWorse = null,
}) {
  const titleId = useId();
  if (!grid?.rows?.length) return null;
  const tones = gridTones(grid.rows, unit, lowerWorse);
  return (
    <Box data-testid="why-grid">
      <Tooltip title={TIP} describeChild arrow>
        <Typography
          id={titleId}
          variant="s3"
          component="p"
          tabIndex={0}
          sx={{
            color: "text.tertiary",
            mb: 0.5,
            width: "fit-content",
            borderRadius: "4px",
            ...focusRing,
          }}
        >
          {TITLE}
        </Typography>
      </Tooltip>
      <Box
        role="table"
        aria-labelledby={titleId}
        sx={{
          display: "grid",
          gridTemplateColumns: "minmax(0, 120px) repeat(2, 76px)",
          gap: 0.5,
          alignItems: "center",
          maxWidth: 1,
        }}
      >
        <Box role="row" sx={{ display: "contents" }}>
          <Head role="columnheader" align="left">
            {LANE_WORD[grid.by] ?? ""}
          </Head>
          <Head role="columnheader">
            <ProofName name={grid.withName} />
          </Head>
          <Head role="columnheader">
            <ProofName name={grid.withoutName} />
          </Head>
        </Box>
        {grid.rows.map((row, r) => (
          <Box
            key={row.key}
            role="row"
            data-testid="why-grid-row"
            sx={{ display: "contents" }}
          >
            <Typography
              variant="s3"
              role="rowheader"
              sx={{ color: "text.secondary", minWidth: 0 }}
            >
              <ProofName name={row.name} />
            </Typography>
            {row.cells.map((cell, c) => (
              <GridCell
                // Two cells, with then without: the index is the side.
                key={c}
                cell={cell}
                tone={tones[r][c]}
                unit={unit}
              />
            ))}
          </Box>
        ))}
      </Box>
    </Box>
  );
}

InteractionGrid.propTypes = {
  /** interactionGridOf(result, eventId). */
  grid: PropTypes.shape({
    by: PropTypes.string.isRequired,
    withName: PropTypes.string.isRequired,
    withoutName: PropTypes.string.isRequired,
    rows: PropTypes.arrayOf(
      PropTypes.shape({
        key: PropTypes.string.isRequired,
        name: PropTypes.string.isRequired,
        cells: PropTypes.array.isRequired,
      }),
    ).isRequired,
  }),
  unit: PropTypes.string,
  /** lowerIsWorse(request): which side of the measure is worse, if any. */
  lowerWorse: PropTypes.bool,
};
