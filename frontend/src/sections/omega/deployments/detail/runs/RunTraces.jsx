import React, { Suspense, useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

// The Observe project page's own traces grid, filtered to this project; the
// grid and its store are not copied, so a trace opens as it does in Observe.
import TraceGrid from "src/sections/projects/LLMTracing/TraceGrid";

import { LoadingRows } from "../../components/SessionGate";
import { windowPhrase } from "../../lib/runMetrics";

const HOURS = { "24h": 24, "7d": 24 * 7, "30d": 24 * 30 };

const noop = () => {};

/** The grid's date filter row for the window ending now. */
function windowFilters(window, now = Date.now()) {
  const hours = HOURS[window] ?? 24;
  return [
    {
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: [
          new Date(now - hours * 3_600_000).toISOString(),
          new Date(now).toISOString(),
        ],
      },
    },
  ];
}

export default function RunTraces({ projectId, window }) {
  // The grid keeps the columns it discovers; Observe's page owns them there.
  const [columns, setColumns] = useState([]);
  const filters = useMemo(() => windowFilters(window), [window]);
  const handleColumns = useCallback((next) => setColumns(next), []);

  return (
    <Box data-testid="run-traces" sx={{ minWidth: 0 }}>
      <Suspense fallback={<LoadingRows />}>
        <TraceGrid
          projectId={projectId}
          filters={filters}
          columns={columns}
          setColumns={handleColumns}
          setFilters={noop}
          setExtraFilters={noop}
          setFilterOpen={noop}
          setLoading={noop}
          compareType="primary"
          cellHeight="Short"
          rangeLabel={windowPhrase(window)}
          enabled
        />
      </Suspense>
    </Box>
  );
}

RunTraces.propTypes = {
  projectId: PropTypes.string.isRequired,
  window: PropTypes.string.isRequired,
};
