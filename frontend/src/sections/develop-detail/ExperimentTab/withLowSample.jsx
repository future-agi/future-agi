import React from "react";
import { Box } from "@mui/material";
import { LOW_SAMPLE_N } from "src/sections/common/Metrics/metricFormat";
import { getRunStatus } from "src/sections/common/Runs/runStatus";
import { lowSampleNote, scoredRowsOf } from "./metricStripModel";
import { LowSampleContext } from "./lowSampleLine";

/**
 * the interface contract C5 (AG-09): a headline cell (Success, Cost per task, Time per task)
 * of a finished run that rests on fewer than LOW_SAMPLE_N scored rows
 * ends its one tooltip with `n=20 rows, fewer than 30, so treat this number
 * as rough.`
 */
export function withLowSample(Cell) {
  const Wrapped = (params) => {
    const run = params?.node?.group ? null : params?.data;
    const status = run ? getRunStatus(run) : null;
    const note =
      run && !status?.active && !status?.waiting ? lowSampleNote(run) : null;
    if (!note) return <Cell {...params} />;
    // The sample size is said once, as the last line of the cell's own
    // tooltip (NumCell reads it), so hovering opens one tooltip; no tag in
    // the cell.
    const line = `n=${scoredRowsOf(run)} rows, fewer than ${LOW_SAMPLE_N}, so treat this number as rough.`;
    return (
      <LowSampleContext.Provider value={line}>
        <Box
          data-testid="lb-low-sample"
          aria-label={note}
          sx={{ position: "relative", width: "100%", height: "100%" }}
        >
          <Cell {...params} />
        </Box>
      </LowSampleContext.Provider>
    );
  };
  Wrapped.displayName = `WithLowSample(${Cell.displayName || Cell.name || "Cell"})`;
  return Wrapped;
}
