import React from "react";
import PropTypes from "prop-types";
import { Box, Link, Typography } from "@mui/material";
import { metricTitle } from "./metricDisplay";

export const LEADERBOARD_DOCS_URL =
  "https://docs.futureagi.com/docs/evaluation/guides/leaderboards";

/**
 * Point-of-use explanation of leaderboard run eligibility, score provenance,
 * metric aggregation, and competition tie-ranking rules.
 */
export default function LeaderboardProvenance({
  variant = "board",
  sortColumn = null,
}) {
  const metricName = sortColumn ? metricTitle(sortColumn) : null;
  const testId =
    variant === "drawer"
      ? "leaderboard-drawer-provenance"
      : "leaderboard-provenance";

  return (
    <Box
      data-testid={testId}
      sx={{
        p: 1.25,
        borderRadius: 1,
        border: 1,
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Typography
        typography="s3"
        color="text.secondary"
        component="p"
        sx={{ m: 0, lineHeight: 1.5 }}
      >
        {variant === "drawer" ? (
          <>
            <strong>Score provenance:</strong> Scores are aggregated from this
            run&apos;s persisted row evaluations (pass rate % for pass/fail
            evals, mean score for numeric evals, and recorded latency, cost, and
            tokens). Ties share the same competition rank (1, 1, 3) across the
            board and drawer.{" "}
          </>
        ) : (
          <>
            <strong>Eligibility &amp; scoring:</strong> Only finished (Completed
            or PartialCompleted) runs matching this board&apos;s datasets and
            rule are ranked
            {metricName ? ` by ${metricName}` : ""}. Scores aggregate persisted
            row evaluations (pass rate % or mean) and recorded system metrics;
            runs missing the ranking metric are listed unranked. Ties share the
            same competition rank (1, 1, 3).{" "}
          </>
        )}
        <Link
          href={LEADERBOARD_DOCS_URL}
          target="_blank"
          rel="noopener noreferrer"
          underline="hover"
          data-testid={`${testId}-docs-link`}
        >
          How leaderboard scoring works
        </Link>
      </Typography>
    </Box>
  );
}

LeaderboardProvenance.propTypes = {
  variant: PropTypes.oneOf(["board", "drawer"]),
  sortColumn: PropTypes.object,
};
