import PropTypes from "prop-types";
import { Box, Skeleton, Stack } from "@mui/material";
import { withStockDensity } from "src/theme/stock-density";

// Bars sit in the divider colour so they show in dark too.
const bar = (sx) => (
  <Skeleton
    variant="rounded"
    animation="wave"
    sx={{ bgcolor: "divider", ...sx }}
  />
);

/** A transcript loading: the search row, then turns shaped like messages. */
function TranscriptSkeletonBase({ turns = 4 }) {
  return (
    <Stack spacing={1} sx={{ px: 2, py: 1.25 }} aria-label="Loading transcript">
      <Stack direction="row" spacing={1}>
        {bar({ flex: 1, height: 32 })}
        {bar({ width: 180, height: 32 })}
      </Stack>
      {Array.from({ length: turns }, (_, i) => (
        <Stack key={i} spacing={0.75} sx={{ px: 1.75, py: 1.25 }}>
          {bar({ width: 90, height: 10 })}
          {bar({ width: i % 2 ? "70%" : "90%", height: 12 })}
        </Stack>
      ))}
    </Stack>
  );
}
TranscriptSkeletonBase.propTypes = { turns: PropTypes.number };

/**
 * A compare column loading, shaped like the call it becomes: its chips, its
 * figures four to a row, a section, then its transcript.
 */
function CompareColumnSkeleton({ figures = 12 }) {
  const lastRowStart = Math.floor((figures - 1) / 4) * 4;
  return (
    <Stack spacing={2} sx={{ p: 2 }} aria-label="Loading call">
      <Stack direction="row" spacing={0.75}>
        {[90, 130, 110].map((w) => (
          <Box key={w}>{bar({ width: w, height: 24 })}</Box>
        ))}
      </Stack>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        {Array.from({ length: figures }, (_, i) => (
          <Stack
            key={i}
            spacing={0.75}
            sx={{
              p: 1.5,
              borderRight: (i + 1) % 4 ? "1px solid" : 0,
              borderBottom: i < lastRowStart ? "1px solid" : 0,
              borderColor: "divider",
            }}
          >
            {bar({ width: "55%", height: 10 })}
            {bar({ width: "40%", height: 16 })}
          </Stack>
        ))}
      </Box>
      <Stack spacing={0.75}>
        {bar({ width: 110, height: 10 })}
        {bar({ height: 36 })}
      </Stack>
      <Box sx={{ mx: -2 }}>
        <TranscriptSkeleton turns={3} />
      </Box>
    </Stack>
  );
}
CompareColumnSkeleton.propTypes = { figures: PropTypes.number };

export default withStockDensity(CompareColumnSkeleton);
export const TranscriptSkeleton = withStockDensity(TranscriptSkeletonBase);
