import { Box, Skeleton } from "@mui/material";
import React from "react";
import { withStockDensity } from "src/theme/stock-density";

const LoadingJobQueries = () => {
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 1.5, paddingTop: 2 }}
    >
      <Skeleton width="100%" height={50} />
      <Skeleton width="100%" height={50} />
      <Skeleton width="100%" height={50} />
      <Skeleton width="100%" height={50} />
      <Skeleton width="100%" height={50} />
    </Box>
  );
};

export default withStockDensity(LoadingJobQueries);
