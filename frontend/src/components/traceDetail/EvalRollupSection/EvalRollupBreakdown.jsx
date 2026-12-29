import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Collapse, Typography } from "@mui/material";

import { passedOfTotal } from "../evalPassWording";
import DisclosureButton from "./DisclosureButton";
import EvalRollupSection from "./index";
import { evalRollupShape } from "./shapes";
import { latestPassCount, uncountedStatuses } from "./utils";

const toggleLabel = (rollup, open) => {
  if (rollup.scope !== "span") {
    if (open) return "Hide per-span breakdown";
    const evalCount = rollup.evals.length;
    const spanIds = new Set();
    for (const evalRow of rollup.evals) {
      for (const span of evalRow.spans || []) {
        // Pending, running, skipped or errored rows have not been evaluated.
        if (
          span.span_id != null &&
          !span.error &&
          !uncountedStatuses.has(span.status)
        )
          spanIds.add(span.span_id);
      }
    }
    const spanCount = spanIds.size;
    const evalLabel = `${evalCount} ${evalCount === 1 ? "eval" : "evals"}`;
    const spanLabel =
      spanCount === 1 ? "on 1 span" : `across ${spanCount} spans`;
    return `Show per-span breakdown · ${evalLabel} ${spanLabel}`;
  }
  const verb = open ? "Hide" : "Show";
  const count = latestPassCount(rollup);
  return count
    ? `${verb} how ${passedOfTotal(count.passed, count.total)} is counted`
    : `${verb} how the pass count is worked out`;
};

// The per-span rollup sits above the existing eval list, collapsed, so the
// list keeps its search, labels, explanations and Fix with Falcon.
const EvalRollupBreakdown = ({ rollup, onSelectSpan }) => {
  const [open, setOpen] = useState(false);
  if (rollup?.error) {
    return (
      <Alert severity="error" sx={{ mb: 1 }}>
        Evaluations are temporarily unavailable.
      </Alert>
    );
  }
  if (!rollup?.evals?.length) return null;
  return (
    <Box sx={{ mb: 1 }}>
      <DisclosureButton
        open={open}
        onClick={() => setOpen((current) => !current)}
      >
        {toggleLabel(rollup, open)}
      </DisclosureButton>
      <Collapse in={open} unmountOnExit>
        <Box sx={{ pt: 1, px: 1.5 }}>
          <Typography
            data-testid="eval-rollup-caption"
            variant="caption"
            color="text.secondary"
            sx={{ display: "block", mb: 1 }}
          >
            {rollup.scope === "trace"
              ? "Counts the latest completed result of each eval on each span."
              : "Counts the latest completed result of each eval."}{" "}
            Earlier runs are not counted.
          </Typography>
          <EvalRollupSection rollup={rollup} onSelectSpan={onSelectSpan} />
        </Box>
      </Collapse>
    </Box>
  );
};

EvalRollupBreakdown.propTypes = {
  rollup: evalRollupShape,
  onSelectSpan: PropTypes.func,
};

export default EvalRollupBreakdown;
