import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import Section from "src/components/section";
import { formatAmount, formatValue } from "./whyApi";

// Where in the traffic the change sits: the saved split by service, its
// answer in numbers ("checkout −37 · overall −31", or "Even across
// services"), and up to four rows, each a dumbbell on one shared scale
// (hollow dot before, filled dot after) and the row's change. Only the
// worst row of an uneven split carries colour. The full name, the before
// and after values and the counts sit in each row's tooltip; each row is
// named by its value and its change, for the keyboard and screen readers.

const DOT = 10;

// The worst row's colour: the failure colour for a change for the worse,
// the success colour for the better, none when the metric has no better
// side.
const hotColor = (worse) =>
  worse === true
    ? "status.danger.solid"
    : worse === false
      ? "status.success.solid"
      : "text.primary";

/** The shared scale of the rows' before and after values. */
function scaleOf(rows, unit) {
  const values = rows
    .flatMap((row) => [row.before, row.after])
    .filter((value) => value !== null);
  if (!values.length) return null;
  let lo = Math.min(...values);
  let hi = Math.max(...values);
  const pad = (hi - lo) * 0.08 || 1;
  lo -= pad;
  hi += pad;
  if (unit === "%") {
    lo = Math.max(0, lo);
    hi = Math.min(100, hi);
  }
  return (value) => ((value - lo) / (hi - lo || 1)) * 100;
}

function rowTip(row, unit) {
  const values =
    row.before !== null && row.after !== null
      ? `${formatValue(row.before, unit)} → ${formatValue(row.after, unit)}`
      : row.after !== null
        ? `${formatValue(row.after, unit)}, new`
        : row.before !== null
          ? `${formatValue(row.before, unit)}, gone`
          : "";
  const n =
    row.n !== null ? `${row.n.toLocaleString("en-US")} counted after` : "";
  const range =
    row.range !== null ? `likely range ±${formatAmount(row.range, unit)}` : "";
  // The name first: a long one is cut short in the row.
  return [row.label, values, n, range].filter(Boolean).join(" · ");
}

function Dumbbell({ row, x, color }) {
  const dot = (value) => ({
    position: "absolute",
    top: 1,
    left: `${x(value)}%`,
    transform: "translateX(-50%)",
    width: DOT,
    height: DOT,
    borderRadius: "50%",
  });
  const both = row.before !== null && row.after !== null;
  const from = both ? Math.min(x(row.before), x(row.after)) : 0;
  const to = both ? Math.max(x(row.before), x(row.after)) : 0;
  return (
    <Box
      aria-hidden
      sx={{ position: "relative", flex: 1, minWidth: 80, height: 12 }}
    >
      {both && (
        <Box
          sx={{
            position: "absolute",
            top: 5,
            height: 2,
            left: `${from}%`,
            width: `${to - from}%`,
            bgcolor: row.worst ? color : "text.disabled",
          }}
        />
      )}
      {row.before !== null && (
        <Box
          sx={{
            ...dot(row.before),
            border: "1.5px solid",
            borderColor: color,
            bgcolor: "background.paper",
          }}
        />
      )}
      {row.after !== null && <Box sx={{ ...dot(row.after), bgcolor: color }} />}
    </Box>
  );
}

Dumbbell.propTypes = {
  row: PropTypes.object.isRequired,
  x: PropTypes.func.isRequired,
  color: PropTypes.string.isRequired,
};

export default function WhereItDropped({ model, worse = null }) {
  if (!model) return null;
  const x = scaleOf(model.rows, model.unit);
  const hot = hotColor(worse);
  return (
    <Section
      component="section"
      aria-label={model.title}
      data-testid="why-where"
      title={model.title}
      description={
        <Box component="span" data-testid="why-where-answer">
          {model.answer}
        </Box>
      }
      actions={
        model.by ? (
          <Typography variant="s3" sx={{ color: "text.tertiary" }}>
            {`By ${model.by}`}
          </Typography>
        ) : null
      }
      sx={{ mt: 3 }}
    >
      {x && model.rows.length > 0 && (
        <Stack role="list" aria-label={model.title}>
          {model.rows.map((row) => {
            const color = row.worst ? hot : "text.secondary";
            return (
              <Tooltip
                key={row.key}
                title={rowTip(row, model.unit)}
                describeChild
                arrow
              >
                <Stack
                  role="listitem"
                  tabIndex={0}
                  // A list item takes no name from its text, so it is named
                  // here; the tooltip describes it.
                  aria-label={`${row.label}, ${row.changeText}`}
                  direction="row"
                  alignItems="center"
                  gap={1.5}
                  data-testid="why-where-row"
                  data-worst={row.worst ? "true" : undefined}
                  sx={{
                    minHeight: 28,
                    borderRadius: "4px",
                    "&:focus-visible": {
                      outline: "2px solid",
                      outlineColor: "border.focus",
                      outlineOffset: 2,
                    },
                  }}
                >
                  <Typography
                    variant="s1"
                    noWrap
                    sx={{ width: 160, flexShrink: 0 }}
                  >
                    {row.label}
                  </Typography>
                  <Dumbbell row={row} x={x} color={color} />
                  <Typography
                    variant="s1"
                    sx={{
                      width: 56,
                      flexShrink: 0,
                      textAlign: "right",
                      fontVariantNumeric: "tabular-nums",
                      fontWeight: row.worst ? 500 : 400,
                      color: row.worst ? hot : "text.primary",
                    }}
                  >
                    {row.changeText}
                  </Typography>
                </Stack>
              </Tooltip>
            );
          })}
        </Stack>
      )}
    </Section>
  );
}

WhereItDropped.propTypes = {
  /** whereModel(result), or null to show nothing. */
  model: PropTypes.shape({
    title: PropTypes.string.isRequired,
    by: PropTypes.string,
    answer: PropTypes.string.isRequired,
    rows: PropTypes.array.isRequired,
    unit: PropTypes.string,
  }),
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
};
