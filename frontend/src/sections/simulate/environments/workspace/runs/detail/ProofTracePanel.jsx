import PropTypes from "prop-types";
import { Alert, Box, Chip, Divider, Stack, Typography } from "@mui/material";

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/**
 * Math / Lean 4 Comparator proof verification trace panel.
 * Renders the Comparator verdict line, permitted-axiom check, kernel result, and
 * sorry/axiom outcome. Deliberately never renders any reference or gold proof text.
 */
export default function ProofTracePanel({ proofTrace }) {
  if (!isPlainRecord(proofTrace)) {
    return null;
  }

  const verdictLine =
    typeof proofTrace.verdict_line === "string" && proofTrace.verdict_line.trim()
      ? proofTrace.verdict_line.trim()
      : null;
  const axiomsOk =
    typeof proofTrace.permitted_axioms_ok === "boolean"
      ? proofTrace.permitted_axioms_ok
      : null;
  const kernelResult =
    typeof proofTrace.kernel_result === "string" && proofTrace.kernel_result.trim()
      ? proofTrace.kernel_result.trim()
      : null;
  const sorryOutcome =
    typeof proofTrace.sorry_or_axiom_outcome === "string" &&
    proofTrace.sorry_or_axiom_outcome.trim()
      ? proofTrace.sorry_or_axiom_outcome.trim()
      : null;
  const permittedAxioms = Array.isArray(proofTrace.permitted_axioms)
    ? proofTrace.permitted_axioms.filter((a) => typeof a === "string" && a.trim())
    : [];

  if (!verdictLine && axiomsOk === null && !kernelResult && !sorryOutcome) {
    return null;
  }

  const kernelPassed =
    kernelResult === "passed" || kernelResult === "accepted";

  return (
    <Box data-testid="proof-trace-panel">
      <Divider sx={{ mb: 1.5 }} />
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1 }}
      >
        <Typography variant="caption" color="text.secondary" fontWeight={600}>
          Proof trace
        </Typography>
        <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap" useFlexGap>
          {axiomsOk !== null && (
            <Chip
              size="small"
              color={axiomsOk ? "success" : "error"}
              variant="outlined"
              data-testid="proof-axioms-chip"
              label={axiomsOk ? "Permitted axioms OK" : "Disallowed axiom"}
            />
          )}
          {kernelResult && (
            <Chip
              size="small"
              color={kernelPassed ? "success" : "error"}
              variant="outlined"
              data-testid="proof-kernel-chip"
              label={`Kernel: ${kernelResult}`}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {sorryOutcome && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="proof-sorry-chip"
              label={`Axiom outcome: ${sorryOutcome}`}
              sx={{ fontFamily: "monospace" }}
            />
          )}
        </Stack>
      </Stack>

      {verdictLine && (
        <Alert
          severity={kernelPassed ? "success" : "warning"}
          variant="outlined"
          data-testid="proof-verdict-line"
          sx={{ py: 0.5, mb: 1, fontFamily: "monospace", fontSize: 12 }}
        >
          {verdictLine}
        </Alert>
      )}

      {permittedAxioms.length > 0 && (
        <Typography
          variant="caption"
          color="text.secondary"
          data-testid="proof-permitted-axioms"
          sx={{ display: "block", fontFamily: "monospace" }}
        >
          Permitted axioms: {permittedAxioms.join(", ")}
        </Typography>
      )}
    </Box>
  );
}

ProofTracePanel.propTypes = {
  proofTrace: PropTypes.shape({
    verdict_line: PropTypes.string,
    permitted_axioms_ok: PropTypes.bool,
    permitted_axioms: PropTypes.arrayOf(PropTypes.string),
    kernel_result: PropTypes.string,
    sorry_or_axiom_outcome: PropTypes.string,
    status: PropTypes.string,
    outcome: PropTypes.string,
  }),
};
