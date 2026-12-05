import PropTypes from "prop-types";
import { Alert, Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";

/**
 * Honest grader-determinism callout for benchmarks with pinned non-deterministic
 * components (e.g. τ²-bench). Distinguishes deterministic checks from pinned
 * LLM-judged checks directly from the API payload without claiming bit-identical
 * determinism.
 */
export default function GraderDeterminismCallout({
  determinism,
  deterministicChecks = [],
  llmJudgedChecks = [],
  determinismNote,
  pinning,
  repeats,
}) {
  if (determinism !== "pinned_nondeterministic" && !pinning) {
    return null;
  }

  const pinParts = [
    pinning?.judgeModelId && `judge_model_id=${pinning.judgeModelId}`,
    pinning?.temperature != null && `temperature=${pinning.temperature}`,
    pinning?.seed != null && `seed=${pinning.seed}`,
    pinning?.judgePromptDigest &&
      `judge_prompt_digest=${pinning.judgePromptDigest}`,
    (pinning?.repeats ?? repeats) != null &&
      `repeats=${pinning?.repeats ?? repeats}`,
  ].filter(Boolean);

  return (
    <Alert
      severity="info"
      variant="outlined"
      icon={<Iconify icon="solar:shield-warning-linear" width={16} />}
      data-testid="grader-determinism-callout"
    >
      <Stack spacing={0.5}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          Pinned non-deterministic grader
        </Typography>
        {determinismNote && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {determinismNote}
          </Typography>
        )}
        {deterministicChecks.length > 0 && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            <Box
              component="span"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              Deterministic checks:
            </Box>{" "}
            <Box
              component="span"
              sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
            >
              {deterministicChecks.join(", ")}
            </Box>
          </Typography>
        )}
        {llmJudgedChecks.length > 0 && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            <Box
              component="span"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              LLM-judged checks:
            </Box>{" "}
            <Box
              component="span"
              sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
            >
              {llmJudgedChecks.join(", ")}
            </Box>
          </Typography>
        )}
        {pinParts.length > 0 && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            <Box
              component="span"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              Pinned LLM judge config:
            </Box>{" "}
            <Box
              component="span"
              sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
            >
              {pinParts.join(" · ")}
            </Box>
          </Typography>
        )}
      </Stack>
    </Alert>
  );
}

GraderDeterminismCallout.propTypes = {
  determinism: PropTypes.string,
  deterministicChecks: PropTypes.arrayOf(PropTypes.string),
  llmJudgedChecks: PropTypes.arrayOf(PropTypes.string),
  determinismNote: PropTypes.string,
  pinning: PropTypes.shape({
    judgeModelId: PropTypes.string,
    temperature: PropTypes.number,
    seed: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    judgePromptDigest: PropTypes.string,
    repeats: PropTypes.number,
  }),
  repeats: PropTypes.number,
};
