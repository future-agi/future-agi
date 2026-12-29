import React from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { Box, Button, Stack, Typography } from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { answerText } from "../instantEvalAnswers";
import { unitMeta } from "../instantEvalUnits";
import { changeSplits, comparable } from "./askChange";
import { answeredSplit } from "./askFilter";
import { askRunKeys, retryServerErrors } from "./useAskRun";
import { formatShares } from "./viz/askAnswers";

// A split is counted on request, so a live run's is read less often than its
// summary; the server counts at most twelve new ones a minute for a run.
const LIVE_SPLIT_MS = 15000;

async function readSplit({ projectId, taskId, tz, split, signal }) {
  const response = await axios.get(endpoints.project.instantEvalSummary(), {
    params: {
      project_id: projectId,
      eval_task_id: taskId,
      tz,
      split: JSON.stringify(split),
    },
    signal,
  });
  return response?.data?.result?.split ?? null;
}

/** The first comparison with rows on both sides, `{ sides, split }`, or null. */
async function readComparison(tries, args) {
  for (const { split, sides } of tries) {
    // eslint-disable-next-line no-await-in-loop -- the next only if this has none
    const found = await readSplit({ ...args, split });
    if (comparable(found)) return { sides, split: found };
  }
  return null;
}

/**
 * The answers to a question asked about a change: those of the rows that ran
 * it beside the rest. Nothing shows when the run has no two sides.
 */
export default function AskChangeSplit({
  projectId,
  taskId,
  tz,
  unit,
  question,
  change,
  live = false,
}) {
  const tries = changeSplits(change);
  const read = useQuery({
    // eslint-disable-next-line @tanstack/query/exhaustive-deps -- tries is read from change
    queryKey: [...askRunKeys.split(projectId, taskId), tz, change, live],
    queryFn: ({ signal }) =>
      readComparison(tries, { projectId, taskId, tz, signal }),
    enabled: Boolean(projectId && taskId && question && tries.length),
    refetchInterval: live ? LIVE_SPLIT_MS : false,
    retry: retryServerErrors,
    meta: { errorHandled: true },
  });
  if (!tries.length) return null;
  if (read.isError && !read.data)
    return (
      <Typography variant="s1" color="text.secondary" role="status">
        The answers before and after the change couldn&apos;t be compared.{" "}
        <Button size="small" onClick={() => read.refetch()}>
          Try again
        </Button>
      </Typography>
    );
  // What was read stays in the cache, also for a run whose question is gone.
  if (!read.data || !question) return null;
  const { sides, split } = read.data;
  const meta = unitMeta(unit);
  const rows = [split.with, split.without].map((side, at) => {
    const answers = answeredSplit(question, side.answers?.[question.configId]);
    const shares = formatShares(
      answers.labels.map((entry) => entry.count),
      answers.answered,
    );
    return {
      name: sides[at],
      answers: answers.answered
        ? answers.labels
            .map((entry, i) => `${shares[i]} ${answerText(entry.label)}`)
            .join(" · ")
        : "No answers yet",
      count: `${answers.answered.toLocaleString()} of ${side.n.toLocaleString()} ${
        side.n === 1 ? meta.noun : meta.plural
      }`,
    };
  });
  return (
    <Box
      component="section"
      aria-label="Answers by change"
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: "8px",
        px: 1.5,
        py: 1,
      }}
    >
      {rows.map((row) => (
        <Stack
          key={row.name}
          direction="row"
          flexWrap="wrap"
          columnGap={2}
          sx={{ py: 0.25, fontVariantNumeric: "tabular-nums" }}
        >
          <Typography variant="s1" sx={{ fontWeight: 600, minWidth: 140 }}>
            {row.name}
          </Typography>
          <Typography variant="s1" sx={{ flex: 1 }}>
            {row.answers}
          </Typography>
          <Typography variant="s1" color="text.secondary">
            {row.count}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}

AskChangeSplit.propTypes = {
  projectId: PropTypes.string.isRequired,
  taskId: PropTypes.string,
  tz: PropTypes.string,
  unit: PropTypes.string.isRequired,
  /** The question in focus. */
  question: PropTypes.object,
  /** What to compare, as the URL keeps it (`changeParam`). */
  change: PropTypes.string,
  live: PropTypes.bool,
};
