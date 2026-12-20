import { Box, Skeleton, Stack, type SkeletonProps } from "@mui/material";

import { GROUP_ROW_PX, HEAD_ROW_PX } from "./traceTable.constants";
import { withStockDensity } from "src/theme/stock-density";

// Widths of the first column's bar, so the rows don't read as one block.
const ROW_WIDTHS = ["62%", "48%", "70%", "54%", "66%", "44%", "58%"];
// The narrow metric columns to the right of the first one.
const METRIC_COLUMNS = 4;

const Bar = (props: SkeletonProps) => (
  <Skeleton variant="rounded" height={10} {...props} />
);

// The calls table before the run's first response: the table's shape, with no
// counts, columns or rows invented ahead of the data.
function TraceTableSkeleton() {
  return (
    <Box role="status" aria-busy="true" aria-label="Loading calls">
      <Stack
        direction="row"
        alignItems="center"
        spacing={3}
        sx={{
          height: HEAD_ROW_PX,
          px: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Skeleton variant="rounded" width={16} height={16} />
        <Bar width="22%" />
        <Box flex={1} />
        {Array.from({ length: METRIC_COLUMNS }, (_, index) => (
          <Bar key={index} width={48} />
        ))}
      </Stack>
      {ROW_WIDTHS.map((width) => (
        <Stack
          key={width}
          direction="row"
          alignItems="center"
          spacing={3}
          sx={{
            height: GROUP_ROW_PX,
            px: 2,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Skeleton variant="rounded" width={16} height={16} />
          <Bar width={width} height={12} />
          <Box flex={1} />
          {Array.from({ length: METRIC_COLUMNS }, (_, index) => (
            <Bar key={index} width={32} />
          ))}
        </Stack>
      ))}
    </Box>
  );
}

export default withStockDensity(TraceTableSkeleton);
