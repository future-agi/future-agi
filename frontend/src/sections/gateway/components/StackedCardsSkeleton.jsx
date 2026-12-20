import PropTypes from "prop-types";
import { Box, Skeleton } from "@mui/material";
import { withStockDensity } from "src/theme/stock-density";

/**
 * Loading placeholder for lists that render StackedRowCards below 640px:
 * same list gap, card padding, border and radius, with a title line, two meta
 * lines and a status pill, so the loading state previews what loads.
 */
function StackedCardsSkeleton({
  count = 3,
  "data-testid": testId = "stacked-cards-skeleton",
}) {
  return (
    <Box
      component="ul"
      role="list"
      aria-busy="true"
      aria-label="Loading"
      data-testid={testId}
      sx={{
        listStyle: "none",
        m: 0,
        p: 0,
        display: "flex",
        flexDirection: "column",
        gap: "8px",
        width: "100%",
        minWidth: 0,
        overflowX: "hidden",
      }}
    >
      {Array.from({ length: count }, (_, i) => (
        <Box
          component="li"
          key={i}
          data-testid="stacked-card-skeleton"
          sx={{
            display: "flex",
            alignItems: "flex-start",
            gap: "8px",
            p: "12px",
            border: "1px solid #e4e4e7",
            borderRadius: "8px",
            bgcolor: "background.paper",
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              flex: 1,
              minWidth: 0,
              display: "flex",
              flexDirection: "column",
              gap: "2px",
            }}
          >
            <Skeleton variant="text" width="55%" height={20} />
            <Skeleton variant="text" width="80%" height={16} />
            <Skeleton variant="text" width="65%" height={16} />
          </Box>
          <Skeleton
            variant="rounded"
            width={56}
            height={22}
            sx={{ flexShrink: 0 }}
          />
        </Box>
      ))}
    </Box>
  );
}

StackedCardsSkeleton.propTypes = {
  count: PropTypes.number,
  "data-testid": PropTypes.string,
};

export default withStockDensity(StackedCardsSkeleton);
