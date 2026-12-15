import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { Box, Button, Tooltip, Typography } from "@mui/material";

import {
  askScopeLabelOf,
  creditsLabel,
  readsLabelOfKinds,
  resultIdOf,
  whenOf,
} from "./askModel";
import { evaluationOfAsk, mappingSummaryOf } from "./evalModel";

/*
  What a saved result says about itself: its id, the evaluator, the parts it
  read, the evidence (which run, which trials) and who saved it, and that the
  run's own results it sits beside were left as they were.
*/
const Row = ({ label, children }) => (
  <Box
    sx={{
      display: "grid",
      gridTemplateColumns: "96px minmax(0, 1fr)",
      columnGap: 2,
      py: 0.75,
      borderBottom: "1px solid",
      borderColor: "divider",
    }}
  >
    <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
      {label}
    </Typography>
    <Box sx={{ typography: "s1", color: "text.primary", minWidth: 0 }}>
      {children}
    </Box>
  </Box>
);
Row.propTypes = { label: PropTypes.string, children: PropTypes.node };

export default function ResultIdentity({ ask, runLabel }) {
  const [showIds, setShowIds] = useState(false);
  const callIds = useMemo(
    () => [...new Set((ask.results || []).map((row) => row.call_execution_id))],
    [ask.results],
  );
  const price = creditsLabel(ask.credits_estimate);
  // An evaluation's result names the evaluation and what each of its inputs
  // read; a typed question's names Instant eval and the parts it read.
  const evaluation = evaluationOfAsk(ask);
  const inputReads = mappingSummaryOf(evaluation?.mapping);
  return (
    <Box sx={{ mt: 2, maxWidth: 640 }}>
      <Row label="Result">
        <Tooltip title={ask.id} placement="top-start">
          <Box component="span">{resultIdOf(ask.id)}</Box>
        </Tooltip>
      </Row>
      <Row label="Evaluator">{evaluation?.name || "Instant eval"}</Row>
      <Row label="Reads">
        {inputReads || readsLabelOfKinds(ask.questions?.[0]?.kinds)}
      </Row>
      <Row label="Evidence">
        <Typography sx={{ typography: "s1" }}>
          {runLabel} · {askScopeLabelOf(ask)} · {ask.requested} trials
        </Typography>
        {callIds.length > 0 && (
          <>
            <Button
              size="small"
              variant="outlined"
              onClick={() => setShowIds((v) => !v)}
              sx={{ mt: 0.75, color: "text.primary" }}
            >
              {showIds ? "Hide trial ids" : "Show trial ids"}
            </Button>
            {showIds && (
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  mt: 0.5,
                  wordBreak: "break-all",
                }}
              >
                {callIds.join(", ")}
              </Typography>
            )}
          </>
        )}
      </Row>
      <Row label="Saved">
        {[
          ask.asked_by ? `By ${ask.asked_by}` : null,
          whenOf(ask.created_at),
          price,
        ]
          .filter(Boolean)
          .join(" · ")}
      </Row>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
        Original results are kept.
      </Typography>
    </Box>
  );
}
ResultIdentity.propTypes = {
  ask: PropTypes.object.isRequired,
  runLabel: PropTypes.string.isRequired,
};
