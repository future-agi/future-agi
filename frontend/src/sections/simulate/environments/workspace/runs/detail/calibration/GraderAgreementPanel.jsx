import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  kappaText,
  percent,
  useGraderAgreement,
  useRegradeLabelledCalls,
} from "src/api/simulate-environments/runCalibration";
import { refusalText } from "../../../evals/refusalText";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";

const REGRADE_FALLBACK = "Couldn't grade the labelled calls again. Try again";
const AGREEMENT_FALLBACK = "Couldn't load grader agreement.";

const baselineText = (grader) =>
  grader.baseline_rate == null
    ? "—"
    : `${percent(grader.baseline_rate)} (always ${grader.baseline_label})`;

/**
 * How well each grader of a finished run agrees with reviewers' verdicts:
 * labelled count, agreement, Cohen's kappa and the score of always giving the
 * most common human answer. A grader can be graded again over only the
 * labelled calls, without running the agent again.
 */
export default function GraderAgreementPanel({
  executionId,
  reviewable = false,
}) {
  // Gate before any hook, so an unfinished run reads nothing.
  if (!reviewable || !executionId) return null;
  return <AgreementTable executionId={executionId} />;
}

GraderAgreementPanel.propTypes = {
  executionId: PropTypes.string,
  reviewable: PropTypes.bool,
};

function AgreementTable({ executionId }) {
  const agreement = useGraderAgreement(executionId);
  const regrade = useRegradeLabelledCalls(executionId);
  const { canRun } = useSimulationAccess();
  const [confirming, setConfirming] = useState(null);
  const [lastResult, setLastResult] = useState(null);

  const graders = agreement.data ?? [];

  const onConfirm = () => {
    const grader = confirming;
    setConfirming(null);
    if (!grader) return;
    regrade.mutate(
      { graderKey: grader.grader_key },
      {
        onSuccess: (data) => setLastResult({ name: grader.name, ...data }),
        onError: (e) =>
          enqueueSnackbar(refusalText(e, REGRADE_FALLBACK), {
            variant: "error",
          }),
      },
    );
  };

  return (
    <Box
      data-testid="grader-agreement-panel"
      sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 2, mt: 2 }}
    >
      <Typography sx={{ typography: "s1", fontWeight: 600 }}>
        Grader agreement
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1.5 }}>
        Compares each grader with the verdicts reviewers set on this run&apos;s
        calls. Kappa corrects agreement for chance; the baseline is the score of
        always giving the most common human answer.
      </Typography>

      {agreement.isLoading && <Skeleton variant="rounded" height={72} />}
      {agreement.isError && (
        // A plan without agreement metrics is refused with its own sentence.
        <Typography sx={{ typography: "s2", color: "error.main" }}>
          {refusalText(agreement.error, AGREEMENT_FALLBACK)}
        </Typography>
      )}
      {!agreement.isLoading && !agreement.isError && graders.length === 0 && (
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          This run has no graders to compare.
        </Typography>
      )}

      {graders.length > 0 && (
        <Table size="small" aria-label="Grader agreement">
          <TableHead>
            <TableRow>
              <TableCell>Grader</TableCell>
              <TableCell align="right">Labelled</TableCell>
              <TableCell align="right">Agreement</TableCell>
              <TableCell align="right">Cohen&apos;s kappa</TableCell>
              <TableCell align="right">Baseline</TableCell>
              <TableCell />
            </TableRow>
          </TableHead>
          <TableBody>
            {graders.map((grader) => (
              <TableRow
                key={grader.grader_key}
                data-testid={`agreement-row-${grader.grader_key}`}
              >
                <TableCell>
                  <Typography sx={{ typography: "s2" }}>
                    {grader.name}
                  </Typography>
                  {(grader.not_applicable > 0 || grader.unscored > 0) && (
                    <Typography
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      {[
                        grader.not_applicable > 0 &&
                          `${grader.not_applicable} N/A`,
                        grader.unscored > 0 &&
                          `${grader.unscored} without a grader verdict`,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </Typography>
                  )}
                </TableCell>
                <TableCell align="right">{grader.labelled}</TableCell>
                <TableCell align="right">
                  {percent(grader.agreement_rate)}
                </TableCell>
                <TableCell align="right">
                  {kappaText(grader.cohens_kappa)}
                </TableCell>
                <TableCell align="right">{baselineText(grader)}</TableCell>
                <TableCell align="right">
                  {grader.regradable && (
                    <Tooltip
                      title={
                        grader.labelled_calls > 0
                          ? ""
                          : "Label at least one call for this grader first"
                      }
                    >
                      <span>
                        <Button
                          size="small"
                          variant="outlined"
                          disabled={
                            !canRun ||
                            regrade.isPending ||
                            grader.labelled_calls === 0
                          }
                          onClick={() => setConfirming(grader)}
                        >
                          {regrade.isPending &&
                          regrade.variables?.graderKey === grader.grader_key
                            ? "Grading…"
                            : "Re-grade labelled calls"}
                        </Button>
                      </span>
                    </Tooltip>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}

      {lastResult && (
        <Stack
          data-testid="regrade-result"
          direction="row"
          spacing={1}
          sx={{ mt: 1.5, typography: "s2" }}
        >
          <Typography sx={{ typography: "s2" }}>
            {lastResult.name}: graded {lastResult.regraded_calls.length}{" "}
            labelled
            {lastResult.regraded_calls.length === 1 ? " call" : " calls"} again.
            Agreement {percent(lastResult.before?.agreement_rate)} →{" "}
            {percent(lastResult.after?.agreement_rate)}, kappa{" "}
            {kappaText(lastResult.before?.cohens_kappa)} →{" "}
            {kappaText(lastResult.after?.cohens_kappa)}.
            {lastResult.failed_calls.length > 0 &&
              ` ${lastResult.failed_calls.length} could not be graded.`}
          </Typography>
        </Stack>
      )}

      <ConfirmDialog
        open={Boolean(confirming) && canRun}
        onClose={() => setConfirming(null)}
        title="Re-grade labelled calls?"
        content={
          <Typography component="span" sx={{ typography: "s2" }}>
            {confirming?.name} grades the {confirming?.labelled_calls} labelled
            {confirming?.labelled_calls === 1 ? " call" : " calls"} of this run
            again with its current settings. The agent is not run again. Each
            evaluation is billed like any other evaluation run.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            onClick={onConfirm}
            sx={{ px: 3 }}
          >
            Re-grade
          </Button>
        }
      />
    </Box>
  );
}

AgreementTable.propTypes = {
  executionId: PropTypes.string.isRequired,
};
