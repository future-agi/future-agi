import React from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

// Matched pairs, one before and one after the change, as one stacked bar:
// how many went worse, how many better and how many stayed unchanged, with a
// one-line legend of a swatch and a number each. What the pairs were matched
// on is in the ⓘ. For a new eval the same runs were scored twice, so the bar
// says so and keeps to neutral fills: neither side is a failure of the agent.
// The page draws it only from saved counts; without them there is no bar.

const PARTS = [
  { key: "worse", word: "worse" },
  { key: "better", word: "better" },
  { key: "same", word: "unchanged" },
];

const COLORS = {
  cause: {
    worse: "status.danger.solid",
    better: "status.success.solid",
    same: "text.disabled",
  },
  measurement: {
    worse: "text.secondary",
    better: "text.tertiary",
    same: "border.strong",
  },
};

const number = (n) => n.toLocaleString("en-US");

export default function FlipBar({ flips, measurement = false }) {
  const colors = measurement ? COLORS.measurement : COLORS.cause;
  const parts = PARTS.filter((part) => flips[part.key] > 0);
  const items = PARTS.map((part) => `${number(flips[part.key])} ${part.word}`);
  const summary = items.join(", ");
  const heading = measurement
    ? `${number(flips.pairs)} runs re-scored with both versions`
    : `${number(flips.pairs)} matched pairs`;
  return (
    <Box data-testid="why-flip-bar" sx={{ maxWidth: 720 }}>
      <Stack direction="row" alignItems="center" gap={0.5}>
        <Typography variant="s1" sx={{ color: "text.secondary" }}>
          {heading}
        </Typography>
        {flips.matchedOn && (
          <Tooltip title={`Matched on ${flips.matchedOn}.`} describeChild arrow>
            <IconButton
              size="small"
              aria-label="What the pairs were matched on"
              sx={{ color: "text.disabled" }}
            >
              <Iconify icon="solar:info-circle-linear" width={14} />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
      <Box
        role="img"
        aria-label={summary}
        sx={{
          display: "flex",
          gap: 0.25,
          height: 16,
          mt: 0.5,
          borderRadius: "4px",
          overflow: "hidden",
        }}
      >
        {parts.map((part) => (
          <Box
            key={part.key}
            data-part={part.key}
            sx={{
              flex: `${flips[part.key]} 1 0`,
              minWidth: 4,
              bgcolor: colors[part.key],
            }}
          />
        ))}
      </Box>
      <Stack direction="row" flexWrap="wrap" sx={{ columnGap: 2, mt: 0.75 }}>
        {parts.map((part) => (
          <Stack key={part.key} direction="row" alignItems="center" gap={0.75}>
            <Box
              aria-hidden
              data-testid={`why-flip-swatch-${part.key}`}
              sx={{ width: 8, height: 8, bgcolor: colors[part.key] }}
            />
            <Typography
              variant="s1"
              data-testid={`why-flip-${part.key}`}
              sx={{ color: "text.secondary" }}
            >
              <Box
                component="span"
                sx={{
                  color: "text.primary",
                  fontWeight: 600,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {number(flips[part.key])}
              </Box>
              {` ${part.word}`}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

FlipBar.propTypes = {
  /** flipsOf(result): whole counts, `pairs` their sum. */
  flips: PropTypes.shape({
    pairs: PropTypes.number.isRequired,
    worse: PropTypes.number.isRequired,
    better: PropTypes.number.isRequired,
    same: PropTypes.number.isRequired,
    matchedOn: PropTypes.string,
  }).isRequired,
  /** A new eval: the same runs scored twice, drawn in neutral fills. */
  measurement: PropTypes.bool,
};
