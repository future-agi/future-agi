import React, { useContext, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Collapse, Typography } from "@mui/material";

import DisclosureButton from "./DisclosureButton";
import { evalVerdictLabel } from "./evalVerdictLabel";
import { SpanInViewContext } from "./spanInViewContext";
import { EVAL_SKIP_NO_REASON, evalSkipReason } from "../evalScores";

const BreakdownRow = ({ row, onSelectSpan }) => {
  const [showExplanation, setShowExplanation] = useState(false);
  const spanInView = useContext(SpanInViewContext);
  const isSpanInView = Boolean(spanInView) && row.span_id === spanInView;
  const hasError = row.error || row.status === "errored";
  const displayValue = hasError
    ? "Error"
    : row.status === "skipped" || row.skipped === true
      ? evalSkipReason(row) || EVAL_SKIP_NO_REASON
      : row.status === "pending" || row.status === "running"
        ? row.status
        : evalVerdictLabel(row.value);
  return (
    <Box sx={{ py: 0.75, borderTop: "1px solid", borderColor: "divider" }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        {!isSpanInView && (
          <Button
            size="small"
            disabled={!onSelectSpan}
            onClick={() => onSelectSpan?.(row.span_id)}
          >
            View span
          </Button>
        )}
        <Typography variant="body2" sx={{ flex: 1 }}>
          {row.span_name || row.span_id}
        </Typography>
        <Typography
          color={hasError ? "error.main" : "text.secondary"}
          variant="body2"
        >
          {displayValue}
        </Typography>
      </Box>
      {row.explanation && (
        <>
          <DisclosureButton
            open={showExplanation}
            onClick={() => setShowExplanation((current) => !current)}
          >
            {showExplanation ? "Hide explanation" : "Show explanation"}
          </DisclosureButton>
          <Collapse in={showExplanation}>
            <Typography variant="body2" color="text.secondary" sx={{ px: 1 }}>
              {row.explanation}
            </Typography>
          </Collapse>
        </>
      )}
    </Box>
  );
};

BreakdownRow.propTypes = {
  row: PropTypes.object.isRequired,
  onSelectSpan: PropTypes.func,
};

export default BreakdownRow;
