import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Box, Button, Stack, Typography } from "@mui/material";
import {
  coverageLine,
  headlineOf,
  kappaText,
  openRowsHref,
  pctText,
} from "./agreementModel";

const tabular = { fontVariantNumeric: "tabular-nums" };

function JudgeColumn({ title, stats }) {
  const labels = stats.labels ?? [];
  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 240,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Typography typography="s2" fontWeight={600}>
        {title}
      </Typography>
      <Typography typography="s2" sx={tabular}>
        {headlineOf(stats)}
      </Typography>
      <Typography typography="s3" color="text.secondary" sx={tabular}>
        {labels
          .map(
            (hl, h) =>
              `Reviewers ${hl}: ${labels
                .map((jl, j) => `judge ${jl} ${stats.matrix?.[h]?.[j] ?? 0}`)
                .join(", ")}`,
          )
          .join(" · ")}
      </Typography>
    </Box>
  );
}

JudgeColumn.propTypes = { title: PropTypes.string, stats: PropTypes.object };

/**
 * The stored scores of two judges on the same rows: each against the
 * reviewers, and the two against each other. Nothing is scored here.
 */
const CompareScores = ({ compare, source, kind }) => {
  const navigate = useNavigate();
  const current = compare.current?.judge_model ?? "Current judge";
  const { agreement, kappa, differ_rows } = compare.judge_vs_judge ?? {};
  const differ = differ_rows ?? [];
  const betweenJudges = [
    `Judge vs judge: ${pctText(agreement)} agree`,
    `κ ${kappaText(kappa)}`,
    `${differ.length} ${differ.length === 1 ? "row differs" : "rows differ"}`,
  ].join(" · ");
  const differHref = openRowsHref(
    source,
    differ,
    `${current} ≠ ${compare.judge_model}`,
  );
  return (
    <Stack gap={1} data-testid="w7-compare-scores">
      <Typography typography="s2" sx={tabular} data-testid="w7-coverage">
        {coverageLine(compare.coverage, compare.judge_model, kind)}
      </Typography>
      {compare.n > 0 ? (
        <>
          <Stack direction={{ xs: "column", md: "row" }} gap={1.5}>
            <JudgeColumn
              title={`${current} (current) vs reviewers`}
              stats={compare.current}
            />
            <JudgeColumn
              title={`${compare.judge_model} vs reviewers`}
              stats={compare}
            />
          </Stack>
          <Stack direction="row" gap={1.5} alignItems="center">
            <Typography typography="s2" sx={tabular} data-testid="w7-jvj">
              {betweenJudges}
            </Typography>
            {differHref ? (
              <Button size="small" onClick={() => navigate(differHref)}>
                Open rows
              </Button>
            ) : null}
          </Stack>
          <Typography typography="s3" color="text.secondary">
            {`Both columns read the scores of ${source?.binding_name} and ${compare.evaluation_name} on the rows both have scored. A score is as old as its last run.`}
          </Typography>
        </>
      ) : null}
    </Stack>
  );
};

CompareScores.propTypes = {
  compare: PropTypes.object.isRequired,
  source: PropTypes.object,
  kind: PropTypes.string,
};

export default CompareScores;
