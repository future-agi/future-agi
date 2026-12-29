import { Box, Typography } from "@mui/material";

import { BENCHMARK_COPY } from "../../../../benchmarks/benchmarkCopy";

export default function BenchmarkExtraEvalsNote() {
  return (
    <Box sx={{ mb: 1.5 }}>
      <Typography
        sx={{
          typography: "s2",
          fontWeight: 600,
          color: "text.secondary",
        }}
      >
        {BENCHMARK_COPY.extraEvalsTitle}
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {BENCHMARK_COPY.extraEvalsNote}
      </Typography>
    </Box>
  );
}
