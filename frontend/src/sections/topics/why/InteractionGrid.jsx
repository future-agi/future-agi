import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ProofName from "./ProofName";
import {
  LANE_WORD,
  formatAmount,
  formatFixed,
  gridDigits,
  gridNote,
  gridTones,
} from "./whyApi";

// Both groups of a change split by the other lane, on the same days: a row
// per prompt version (or model), a column for the traces with the change
// and one for those without. A cell near the worse side is tinted, and a
// line under the grid says which axis moves the number. A group with too
// few traces in a cell shows a muted dash. Every cell is written at the
// same decimals. Nothing shows without a grid, or with one row only, which
// would only repeat the bars.

const TITLE = "by prompt version and model, same days";
const tipFor = (noun) =>
  `Both groups on the same days, split by up to the two most common prompt versions or models they ran on. ${noun[0].toUpperCase()}${noun.slice(1)} on any other are in the overall comparison only. A dash: too few ${noun}.`;

// The row names, then the two value columns. A value column is at least
// 76px and grows to its header's narrowest whole width, so a long model
// name ("anthropic/" over "claude-haiku-5-5") never runs into the next
// column's header.
// eslint-disable-next-line react-refresh/only-export-components
export const GRID_COLUMNS =
  "minmax(0, 120px) repeat(2, minmax(76px, min-content))";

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
function cellTip(cell, unit, noun) {
  return [
    isCount(cell.n) ? `${cell.n.toLocaleString("en-US")} ${noun}` : "",
    isCount(cell.ci) ? `±${formatAmount(cell.ci, unit)}` : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

function GridCell({ cell, tone, unit, digits, noun }) {
  const tip = cell ? cellTip(cell, unit, noun) : "";
  const box = (
    <Box
      role="cell"
      data-testid="why-grid-cell"
      data-tone={tone}
      tabIndex={tip ? 0 : undefined}
      aria-label={cell ? undefined : `Too few ${noun}`}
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
          <Iconify icon="solar:danger-triangle-linear" width={11} aria-hidden />
        </Box>
      )}
      <Typography
        variant="s3"
        component="span"
        sx={{ color: "inherit", fontVariantNumeric: "tabular-nums" }}
      >
        {cell ? formatFixed(cell.value, unit, digits) : "–"}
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
  digits: PropTypes.number.isRequired,
  noun: PropTypes.string.isRequired,
};

// A column's header; one that wraps to two lines keeps its last line on
// the cells.
function Head({ children, role, align = "right" }) {
  return (
    <Typography
      variant="s3"
      role={role}
      sx={{
        color: "text.tertiary",
        textAlign: align,
        minWidth: 0,
        alignSelf: "end",
      }}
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
  measure = "",
  noun = "traces",
}) {
  const titleId = useId();
  if (!grid?.rows || grid.rows.length < 2) return null;
  const tones = gridTones(grid.rows, unit, lowerWorse);
  const digits = gridDigits(grid.rows, unit);
  const note = gridNote(grid, unit);
  // A sentence: its first letter capital, "Error rate by prompt version…".
  const title = measure
    ? `${measure[0].toUpperCase()}${measure.slice(1)} ${TITLE}`
    : `${TITLE[0].toUpperCase()}${TITLE.slice(1)}`;
  return (
    <Box data-testid="why-grid">
      <Tooltip title={tipFor(noun)} describeChild arrow>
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
          {title}
        </Typography>
      </Tooltip>
      <Box
        role="table"
        aria-labelledby={titleId}
        sx={{
          display: "grid",
          gridTemplateColumns: GRID_COLUMNS,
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
                digits={digits}
                noun={noun}
              />
            ))}
          </Box>
        ))}
      </Box>
      {note && (
        <Typography
          variant="s3"
          component="p"
          data-testid="why-grid-note"
          sx={{ color: "text.secondary", mt: 0.5 }}
        >
          {note}
        </Typography>
      )}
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
  /** gridMeasure(explanation): the measure the title names. */
  measure: PropTypes.string,
  /** What a cell's count counts: "traces", or a topic's "sessions". */
  noun: PropTypes.string,
};
