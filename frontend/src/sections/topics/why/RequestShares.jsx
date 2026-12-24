import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";

// Which requests, inside a new kind of request's cause row: each topic's
// share of the sessions before the change and after it, two bars on one
// scale ("Cancel subscription 0% → 6%"), then a key.

const pct = (value) => `${Math.round(value)}%`;

export default function RequestShares({ rows }) {
  const theme = useTheme();
  if (!rows?.length) return null;
  const top = Math.max(...rows.map((row) => Math.max(row.before, row.after)));
  const scale = top > 0 ? top : 1;
  const before = theme.palette.text.disabled;
  const after = seriesColor(theme, 0);
  const bar = (value, color) => (
    <Box
      sx={{
        height: 6,
        borderRadius: "2px",
        width: `${(value / scale) * 100}%`,
        minWidth: value > 0 ? 2 : 0,
        bgcolor: color,
      }}
    />
  );
  return (
    <Box data-testid="why-request-shares">
      <Typography variant="s1" sx={{ fontWeight: 500, mb: 0.75 }}>
        Which requests
      </Typography>
      <Box
        component="ul"
        aria-label="Each topic's share of sessions, before and after"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
          display: "grid",
          gridTemplateColumns: "minmax(120px, 200px) minmax(80px, 1fr) auto",
          columnGap: 1.5,
          rowGap: 0.75,
          alignItems: "center",
          maxWidth: 560,
        }}
      >
        {rows.map((row) => (
          <Box
            key={row.key}
            component="li"
            data-testid="why-request-share"
            data-new={row.isNew ? "true" : undefined}
            sx={{ display: "contents" }}
          >
            {/* The new kind of request, the cause, reads a step stronger. */}
            <Typography
              variant="s1"
              noWrap
              title={row.name}
              sx={{ fontWeight: row.isNew ? 500 : 400 }}
            >
              {row.name}
            </Typography>
            <Stack gap="2px" aria-hidden>
              {bar(row.before, before)}
              {bar(row.after, after)}
            </Stack>
            <Typography
              variant="s1"
              sx={{
                color: "text.secondary",
                fontVariantNumeric: "tabular-nums",
                whiteSpace: "nowrap",
              }}
            >
              {`${pct(row.before)} → ${pct(row.after)}`}
            </Typography>
          </Box>
        ))}
      </Box>
      <Stack
        direction="row"
        gap={2}
        aria-hidden
        sx={{ mt: 0.75, typography: "s3", color: "text.secondary" }}
      >
        {[
          ["Before", before],
          ["After", after],
        ].map(([word, color]) => (
          <Stack key={word} direction="row" alignItems="center" gap={0.5}>
            <Box
              sx={{
                width: 10,
                height: 6,
                borderRadius: "2px",
                bgcolor: color,
              }}
            />
            {word}
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

RequestShares.propTypes = {
  /** mixShares(result, eventId): `{ key, name, before, after, isNew }`. */
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
      before: PropTypes.number.isRequired,
      after: PropTypes.number.isRequired,
      isNew: PropTypes.bool,
    }),
  ),
};
