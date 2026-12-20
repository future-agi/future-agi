import PropTypes from "prop-types";
import { Box, Skeleton, Stack } from "@mui/material";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { GUT, ROW } from "./compareLayout";
import { withStockDensity } from "src/theme/stock-density";

/* While the comparison is read: the gutter's real labels, lane heads and rows as bars. */
function CompareLoading({ a, b }) {
  const bar = { bgcolor: "divider" };
  return (
    <Stack aria-busy="true" aria-label={C.loading} sx={{ px: 1.5, py: 1.5 }}>
      <Stack direction="row" spacing={1.5} sx={{ pl: `${GUT}px`, mb: 1 }}>
        {[0, 1, 2, 3].map((i) => (
          <Skeleton
            key={i}
            variant="rounded"
            width={110}
            height={40}
            sx={bar}
          />
        ))}
      </Stack>
      <Stack
        direction="row"
        spacing={3}
        sx={{ typography: "s3", fontWeight: 600, color: "text.tertiary" }}
      >
        <Box>{C.trialLabel(a)}</Box>
        <Box>{C.trialLabel(b)}</Box>
      </Stack>
      {[38, 62, 24, 50, 70].map((w) => (
        <Stack
          key={w}
          direction="row"
          alignItems="center"
          spacing={3}
          sx={{ height: ROW }}
        >
          <Skeleton variant="rounded" width={36} height={10} sx={bar} />
          <Skeleton variant="rounded" width={36} height={10} sx={bar} />
          <Skeleton
            variant="rounded"
            width={`${w}%`}
            height={4}
            sx={{ ...bar, ml: 6 }}
          />
        </Stack>
      ))}
    </Stack>
  );
}
CompareLoading.propTypes = {
  a: PropTypes.number.isRequired,
  b: PropTypes.number.isRequired,
};

export default withStockDensity(CompareLoading);
