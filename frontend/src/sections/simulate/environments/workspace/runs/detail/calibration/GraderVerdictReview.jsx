import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import {
  VERDICT_OPTIONS,
  useClearVerdictOverride,
  useSetVerdictOverride,
  useVerdictOverrides,
} from "src/api/simulate-environments/runCalibration";
import { refusalText } from "../../../evals/refusalText";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";

const SAVE_FALLBACK = "Couldn't save your verdict. Try again";
const CLEAR_FALLBACK = "Couldn't clear your verdict. Try again";

const graderVerdictText = (passed) =>
  passed === true ? "Passed" : passed === false ? "Failed" : "No verdict";

/**
 * Your own verdict on each grader's result for one call of a finished run.
 * Agreement between graders and these verdicts is shown on the run's
 * Analytics tab.
 */
export default function GraderVerdictReview({
  executionId,
  callId,
  evals = [],
  reviewable = false,
}) {
  // Gate before any hook, so a call of an unfinished run reads nothing.
  if (!reviewable || !executionId || !callId || evals.length === 0) return null;
  return (
    <VerdictReviewList
      executionId={executionId}
      callId={callId}
      evals={evals}
    />
  );
}

function VerdictReviewList({ executionId, callId, evals }) {
  const overrides = useVerdictOverrides(executionId);
  const mine = useMemo(() => {
    const byGrader = new Map();
    (overrides.data ?? [])
      .filter((row) => row.call_execution_id === callId && row.is_mine)
      .forEach((row) => byGrader.set(row.grader_key, row));
    return byGrader;
  }, [overrides.data, callId]);

  return (
    <Box
      data-testid="grader-verdict-review"
      sx={{ borderTop: 1, borderColor: "divider", px: 2, py: 1.5 }}
    >
      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
        Review grader verdicts
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1 }}>
        Mark where you agree with each grader. Your verdicts feed the agreement
        shown on the run&apos;s Analytics tab.
      </Typography>
      <Stack spacing={1.25}>
        {evals.map((result) => (
          <VerdictRow
            // Per call: a grader has the same id on every call of the run, and
            // a note typed on one call must not carry over to the next.
            key={`${callId}:${result.id}`}
            executionId={executionId}
            callId={callId}
            result={result}
            mine={mine.get(String(result.id)) ?? null}
          />
        ))}
      </Stack>
    </Box>
  );
}

GraderVerdictReview.propTypes = {
  executionId: PropTypes.string,
  callId: PropTypes.string,
  evals: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      name: PropTypes.string,
      passed: PropTypes.bool,
    }),
  ),
  reviewable: PropTypes.bool,
};

VerdictReviewList.propTypes = {
  executionId: PropTypes.string.isRequired,
  callId: PropTypes.string.isRequired,
  evals: GraderVerdictReview.propTypes.evals,
};

function VerdictRow({ executionId, callId, result, mine }) {
  const { canRun } = useSimulationAccess();
  const setVerdict = useSetVerdictOverride(executionId);
  const clearVerdict = useClearVerdictOverride(executionId);
  const [note, setNote] = useState(mine?.note ?? "");
  useEffect(() => setNote(mine?.note ?? ""), [mine?.note]);
  const busy = setVerdict.isPending || clearVerdict.isPending;
  const graderKey = String(result.id);

  const save = (verdict, nextNote = note) => {
    if (!verdict) return;
    setVerdict.mutate(
      { callId, graderKey, verdict, note: nextNote },
      {
        onError: (e) =>
          enqueueSnackbar(refusalText(e, SAVE_FALLBACK), { variant: "error" }),
      },
    );
  };

  const clear = () =>
    clearVerdict.mutate(
      { callId, graderKey },
      {
        onSuccess: () => setNote(""),
        onError: (e) =>
          enqueueSnackbar(refusalText(e, CLEAR_FALLBACK), {
            variant: "error",
          }),
      },
    );

  return (
    <Box data-testid={`verdict-row-${graderKey}`}>
      <Stack direction="row" alignItems="center" spacing={1}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography noWrap sx={{ typography: "s2" }}>
            {result.name || "Evaluation"}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Grader: {graderVerdictText(result.passed)}
          </Typography>
        </Box>
        <ToggleButtonGroup
          size="small"
          exclusive
          value={mine?.verdict ?? null}
          disabled={!canRun || busy}
          onChange={(_, verdict) => save(verdict)}
          aria-label={`Your verdict for ${result.name || "this evaluation"}`}
        >
          {VERDICT_OPTIONS.map((option) => (
            <ToggleButton key={option.value} value={option.value}>
              {option.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
        {mine && (
          <Button
            size="small"
            color="inherit"
            disabled={!canRun || busy}
            onClick={clear}
          >
            Clear
          </Button>
        )}
      </Stack>
      {mine && (
        <TextField
          size="small"
          fullWidth
          placeholder="Add a note (optional)"
          value={note}
          disabled={!canRun || busy}
          onChange={(e) => setNote(e.target.value)}
          onBlur={() => {
            if (note !== (mine.note ?? "")) save(mine.verdict, note);
          }}
          inputProps={{ maxLength: 2000, "aria-label": "Verdict note" }}
          sx={{ mt: 0.75 }}
        />
      )}
    </Box>
  );
}

VerdictRow.propTypes = {
  executionId: PropTypes.string.isRequired,
  callId: PropTypes.string.isRequired,
  result: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
    passed: PropTypes.bool,
  }).isRequired,
  mine: PropTypes.shape({
    verdict: PropTypes.string,
    note: PropTypes.string,
  }),
};
