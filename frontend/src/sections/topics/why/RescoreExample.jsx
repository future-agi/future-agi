import React, { useCallback } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import { changedLine, hasLines } from "./changedLine";
import useFlashLine from "./useFlashLine";
import { exampleTurns } from "./whyRescore";

// "One example" for a change in how the number is measured: one run the
// re-score scored with both versions, shown once with both verdicts ("Tone
// v3 · Pass", "Tone v4 · Fail"), since it is the same conversation scored
// twice. Its request and reply come from the run's trace; the reply, which
// the new version fails, carries a "Rubric line" link to the line of the
// eval's diff it follows (changedLine), when the page shows that diff. Open
// opens the run.

const EVAL_DIFF = '[data-testid="why-eval-diff"]';
const ROLE = { user: "User", assistant: "Agent" };

const traceHref = (projectId, traceId) =>
  `/dashboard/observe/${encodeURIComponent(projectId)}/trace/${encodeURIComponent(traceId)}`;

function rubricLine(reply) {
  const diff = document.querySelector(EVAL_DIFF);
  return hasLines(diff) ? changedLine(diff, reply) : null;
}

export default function RescoreExample({ model, projectId, rubric = false }) {
  const { traceId } = model.example;
  const detail = useGetTraceDetail(traceId, { projectId });
  const turns = exampleTurns(detail.data);
  const last = turns[turns.length - 1];
  const reply = last?.role === "assistant" ? last.text : "";
  const flash = useFlashLine(useCallback(() => rubricLine(reply), [reply]));
  return (
    <Box data-testid="why-rescore-example">
      <Typography variant="m3" component="h4" sx={{ mb: 1 }}>
        One example
      </Typography>
      <Box
        sx={{
          maxWidth: 640,
          p: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          gap={1}
          sx={{ mb: turns.length ? 1 : 0 }}
        >
          <StatusBadge status="passed" label={`${model.old} · Pass`} />
          <StatusBadge status="failed" label={`${model.new} · Fail`} />
          {projectId && (
            <Button
              component={RouterLink}
              to={traceHref(projectId, traceId)}
              variant="outlined"
              color="inherit"
              size="small"
              aria-label="Open the example run"
              sx={{ ml: "auto", flexShrink: 0 }}
            >
              Open
            </Button>
          )}
        </Stack>
        {detail.isPending && (
          <ContentSkeleton variant="panel" label="Loading the example" />
        )}
        <Stack gap={1}>
          {turns.map((turn) => {
            const fails = turn.role === "assistant";
            return (
              <Box
                key={turn.role}
                data-testid="why-rescore-example-turn"
                data-fails={fails ? "true" : "false"}
                sx={{
                  px: 1,
                  py: 0.5,
                  borderRadius: "4px",
                  borderLeftWidth: 2,
                  borderLeftStyle: "solid",
                  borderLeftColor: fails
                    ? "status.danger.solid"
                    : "transparent",
                  bgcolor: fails ? "status.danger.bg" : "transparent",
                }}
              >
                <Typography
                  variant="s3"
                  component="p"
                  sx={{ color: "text.tertiary" }}
                >
                  {ROLE[turn.role]}
                </Typography>
                <Typography
                  variant="s1"
                  component="p"
                  sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
                >
                  {turn.text}
                </Typography>
                {fails && rubric && (
                  <Link
                    component="button"
                    type="button"
                    variant="s3"
                    underline="hover"
                    onClick={flash}
                    sx={{
                      mt: 0.5,
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 0.5,
                    }}
                  >
                    <Iconify icon="solar:notes-linear" width={13} aria-hidden />
                    Rubric line
                  </Link>
                )}
              </Box>
            );
          })}
        </Stack>
      </Box>
    </Box>
  );
}

RescoreExample.propTypes = {
  /** rescoreModel(explanation), with its `example`. */
  model: PropTypes.shape({
    old: PropTypes.string.isRequired,
    new: PropTypes.string.isRequired,
    example: PropTypes.shape({ traceId: PropTypes.string.isRequired })
      .isRequired,
  }).isRequired,
  /** The explanation's project, which the trace read is pinned to. */
  projectId: PropTypes.string,
  /** Whether the page shows the eval's diff for "Rubric line" to open. */
  rubric: PropTypes.bool,
};
