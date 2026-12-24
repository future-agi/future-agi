import {
  Box,
  Button,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import { useState } from "react";
import { useExperimentRunItems } from "src/api/develop/experiment-run-traces";
import { failedEvalSentence } from "src/sections/experiment-detail/results/cells/cellCommon";
import { formatTrendValue } from "./scoreTrendModel";

const PAGE = 50;

const asText = (value) =>
  typeof value === "string" ? value : JSON.stringify(value);

// The server cuts a long value and says so.
const cut = (value, truncated) => `${asText(value)}${truncated ? "…" : ""}`;

const answerText = (item) => {
  if (item.error != null)
    return cut(item.error?.message ?? item.error, item.error_truncated);
  return item.output == null ? "-" : cut(item.output, item.output_truncated);
};

const scoreText = (ref, bindings) => {
  if (ref.value == null)
    return ref.status === "error" ? "Could not be scored" : "No score";
  const binding = bindings.find((b) => b.metric_id === ref.metric_id);
  return binding?.output_type_normalized === "pass_fail"
    ? ref.value
      ? "Passed"
      : "Failed"
    : formatTrendValue("mean", ref.value);
};

const longText = {
  maxHeight: 160,
  overflowY: "auto",
  whiteSpace: "pre-wrap",
  overflowWrap: "anywhere",
};

// The answers and scores of a run that recorded no trace: an evaluation of
// traces that already existed, or results uploaded without trace ids.
const ExperimentRunItemsTable = ({ runId, bindings }) => {
  const [offset, setOffset] = useState(0);
  const items = useExperimentRunItems(runId, { limit: PAGE, offset });
  const page = items.data;

  if (items.isError)
    return (
      <Typography
        variant="s2"
        color="error.main"
        data-testid="experiment-run-items-error"
      >
        The results of this run could not be loaded. Reload the page to try
        again.
      </Typography>
    );
  if (!page) return <Skeleton height={64} />;
  return (
    <>
      <Box sx={{ overflowX: "auto", maxWidth: "100%" }}>
        <Table size="small" data-testid="experiment-run-items-table">
          <TableHead>
            <TableRow>
              <TableCell>Example</TableCell>
              <TableCell>Trial</TableCell>
              <TableCell>Answer</TableCell>
              <TableCell>Score</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {page.items.map((item) => (
              <TableRow key={item.id} data-testid="experiment-run-item-row">
                <TableCell title={item.example_id}>
                  {item.example_id.slice(0, 8)}
                </TableCell>
                <TableCell>{item.trial_number}</TableCell>
                <TableCell sx={{ minWidth: 240 }}>
                  <Box
                    sx={{
                      ...longText,
                      color: item.error != null ? "error.main" : undefined,
                    }}
                  >
                    {answerText(item)}
                  </Box>
                </TableCell>
                <TableCell sx={{ minWidth: 240 }}>
                  {item.score_refs.length === 0
                    ? "-"
                    : item.score_refs.map((ref, i) => (
                        <Box key={`${ref.metric_id}-${i}`} sx={longText}>
                          {[
                            scoreText(ref, bindings),
                            // A failed evaluation's stored text is raw.
                            ref.status === "error"
                              ? failedEvalSentence(ref.explanation)
                              : ref.explanation,
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </Box>
                      ))}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      {offset > 0 || page.has_more ? (
        <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
          <Button
            size="small"
            disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - PAGE))}
          >
            Previous
          </Button>
          <Button
            size="small"
            disabled={!page.has_more}
            onClick={() => setOffset(offset + PAGE)}
          >
            Next
          </Button>
        </Box>
      ) : null}
    </>
  );
};

ExperimentRunItemsTable.propTypes = {
  runId: PropTypes.string.isRequired,
  bindings: PropTypes.array.isRequired,
};

export default ExperimentRunItemsTable;
