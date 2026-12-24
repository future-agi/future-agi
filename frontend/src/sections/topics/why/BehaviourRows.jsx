import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Tooltip, Typography } from "@mui/material";
import {
  VISIBLE_ROWS,
  dumbbellOf,
  hotColor,
  moreText,
  rowTitle,
  rowValues,
  shortText,
  valueText,
} from "./whyBehaviour";

// What the runs with the change do differently from the runs without it on
// the same days, one measure per row: a short label, a dumbbell on the row's
// own scale (hollow dot without the change, filled dot with it) and the two
// values, a per-run count with its unit ("/run"). Three rows show at rest and
// the rest sit behind "+n more". Only the row with the largest standardised
// change carries colour, and only when that change is more than trivial.

const DOT = 10;
const dot = {
  position: "absolute",
  top: 5,
  width: DOT,
  height: DOT,
  borderRadius: "50%",
  transform: "translateX(-50%)",
  boxSizing: "border-box",
};

function Dumbbell({ row, color }) {
  const at = dumbbellOf(row);
  if (!at) return <Box aria-hidden sx={{ height: 20 }} />;
  const left = Math.min(at.from, at.to);
  const right = Math.max(at.from, at.to);
  return (
    <Box aria-hidden sx={{ position: "relative", height: 20 }}>
      <Box
        sx={{
          position: "absolute",
          top: 9,
          height: 2,
          left: `${left}%`,
          width: `${right - left}%`,
          bgcolor: color ?? "divider",
        }}
      />
      <Box
        data-testid="why-dumbbell-without"
        sx={{
          ...dot,
          left: `${at.from}%`,
          border: "2px solid",
          borderColor: color ?? "text.tertiary",
          bgcolor: "background.paper",
        }}
      />
      <Box
        data-testid="why-dumbbell-with"
        sx={{ ...dot, left: `${at.to}%`, bgcolor: color ?? "text.tertiary" }}
      />
    </Box>
  );
}

Dumbbell.propTypes = {
  row: PropTypes.object.isRequired,
  color: PropTypes.string,
};

function Row({ row, sides, worse, groups }) {
  const color = row.hot ? hotColor(worse) : null;
  const values = rowValues(row);
  const tip = [
    rowTitle(row),
    `${sides.a} ${values.a}`,
    `${sides.b} ${values.b}`,
  ].join(" · ");
  return (
    <Tooltip title={tip} placement="top-start" describeChild>
      <Box
        role="listitem"
        tabIndex={0}
        data-key={row.key}
        data-hot={row.hot ? "true" : "false"}
        sx={{
          display: "grid",
          gridTemplateColumns: "160px minmax(0, 1fr) 136px",
          columnGap: 1.5,
          alignItems: "center",
          minHeight: 24,
        }}
      >
        <Typography variant="s1" noWrap sx={{ color: "text.primary" }}>
          {shortText(row.label)}
        </Typography>
        <Dumbbell row={row} color={color} />
        <Typography
          variant="s1"
          noWrap
          data-testid="why-behaviour-values"
          sx={{
            textAlign: "right",
            fontVariantNumeric: "tabular-nums",
            color: row.hot ? "text.primary" : "text.secondary",
            fontWeight: row.hot ? 500 : 400,
          }}
        >
          {valueText(row, groups)}
        </Typography>
      </Box>
    </Tooltip>
  );
}

Row.propTypes = {
  row: PropTypes.object.isRequired,
  sides: PropTypes.shape({ a: PropTypes.string, b: PropTypes.string })
    .isRequired,
  worse: PropTypes.bool,
  groups: PropTypes.bool,
};

export default function BehaviourRows({
  rows,
  sides,
  worse = null,
  groups = false,
}) {
  const [all, setAll] = useState(false);
  const hidden = rows.length - VISIBLE_ROWS;
  const shown = all ? rows : rows.slice(0, VISIBLE_ROWS);
  return (
    <Box sx={{ maxWidth: 720 }}>
      <Box
        role="list"
        aria-label="Measures, without and with the change"
        sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
      >
        {shown.map((row, index) => (
          <Row
            key={`${row.key}-${index}`}
            row={row}
            sides={sides}
            worse={worse}
            groups={groups}
          />
        ))}
      </Box>
      {hidden > 0 && (
        <Button
          size="small"
          color="inherit"
          aria-expanded={all}
          onClick={() => setAll((open) => !open)}
          sx={{ mt: 0.5, px: 0.5, color: "text.secondary" }}
        >
          {all ? "Show less" : moreText(hidden)}
        </Button>
      )}
    </Box>
  );
}

BehaviourRows.propTypes = {
  /** rowsOf(summary.rows): largest change first, the first one `hot`. */
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      a: PropTypes.number,
      b: PropTypes.number,
      unit: PropTypes.string,
      per: PropTypes.bool,
      change: PropTypes.number,
      hot: PropTypes.bool,
    }),
  ).isRequired,
  /** The two sides' names: `a` without the change, `b` with it. */
  sides: PropTypes.shape({ a: PropTypes.string, b: PropTypes.string })
    .isRequired,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** The sides are groups (a new mix of requests): values read "a vs b". */
  groups: PropTypes.bool,
};
