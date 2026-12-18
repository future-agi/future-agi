import React from "react";
import PropTypes from "prop-types";
import { Box, Chip, Stack, Tooltip, Typography } from "@mui/material";

// Other numbers the same change moved: one quiet chip per measure, the
// sessions without the change → those with it, on the same days. A measure
// that reads the same on both sides says "no change". Nothing shows when the
// run compared no other measure.

const TIP = "Without this change → with it, same days";

// The design system's focus ring.
const focusRing = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

export default function AlsoMoved({ items }) {
  if (!Array.isArray(items) || !items.length) return null;
  return (
    <Box data-testid="why-also-moved">
      <Tooltip title={TIP} describeChild arrow>
        <Typography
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
          Also moved
        </Typography>
      </Tooltip>
      <Stack direction="row" flexWrap="wrap" gap={0.75} role="list">
        {items.map((item) => (
          <Chip
            key={item.key}
            role="listitem"
            size="small"
            variant="outlined"
            data-testid="why-also-moved-chip"
            label={
              item.same
                ? `${item.label} · no change`
                : `${item.label} ${item.withoutText} → ${item.withText}`
            }
            sx={{ fontVariantNumeric: "tabular-nums" }}
          />
        ))}
      </Stack>
    </Box>
  );
}

AlsoMoved.propTypes = {
  /** alsoMovedOf(result, eventId). */
  items: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      withoutText: PropTypes.string.isRequired,
      withText: PropTypes.string.isRequired,
      same: PropTypes.bool,
    }),
  ),
};
