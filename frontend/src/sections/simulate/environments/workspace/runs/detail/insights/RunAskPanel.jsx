import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Chip,
  IconButton,
  InputBase,
  Stack,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { Answer } from "src/sections/projects/Insights/AskPanel";
import {
  insightsCreditRefusal,
  insightsErrorMessage,
} from "src/sections/projects/Insights/insightsApi";
import { assignAskRefs } from "src/sections/projects/Insights/insightsCitations";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  ASK_INTERRUPTED,
  ASK_QUESTION_MAX,
  askHistory,
  normalizeAnswer,
  readAskThread,
  settleAskTurn,
  writeAskThread,
} from "src/sections/projects/Insights/insightsReport";
import { useReport } from "src/sections/projects/Insights/reportContext";

import {
  askRunReport,
  runInsightsKeys,
} from "src/api/simulate-environments/runInsights";

/*
  Questions about a run report: the follow-up box pinned to the bottom of the
  report, with suggested questions, and the answers above it. Each answer is
  Observe's shared Insights `Answer`, with its thread store and answer
  checks; the question goes to the run's own ask route. Observe's panel names
  traces, sessions or users and checks a question's price first; a run
  report reads trials, and a question it can't pay for is refused by the
  server, whose reason shows on the answer.
*/
// A question keeps going when its panel unmounts (a category opened leaves
// the tab): it is answered and charged anyway. Its answer is kept here until
// a panel for that report collects it, or written into the stored thread.
const pending = new Map();
const turnKey = (runId, turnId) => `${runId}/${turnId}`;

/** One question, answered: the turn's new fields, never a throw. */
async function answerOf(executionId, runId, question, history) {
  try {
    const reply = normalizeAnswer(
      await askRunReport(executionId, runId, { question, history }),
    );
    return reply.error
      ? { ...reply, status: "error" }
      : { ...reply, status: "done" };
  } catch (error) {
    return {
      status: "error",
      error: insightsErrorMessage(
        error,
        "This question couldn't be answered.",
        "No answer right now. Ask again shortly.",
      ),
      billing: insightsCreditRefusal(error) !== null,
    };
  }
}

// Trials the report read: its totals once done, else the run's own count.
const trialsReadBy = (run) =>
  run.result?.totals?.count ?? run.analysed_count ?? 0;

const newTurnId = () =>
  `t${Date.now().toString(36)}${Math.floor(Math.random() * 1e6).toString(36)}`;

const SUGGESTIONS = [
  "Which personas are hit hardest?",
  "Which scenarios fail every repeat?",
  "What do the passing trials do differently?",
];

export default function RunAskPanel({
  run,
  executionId,
  templateTitle,
  disabledReason = null,
}) {
  const report = useReport();
  const client = useQueryClient();
  const runId = run.id;
  const blocked = Boolean(disabledReason);
  const [thread, setThread] = useState(() => readAskThread(runId));
  const [draft, setDraft] = useState("");
  const live = useRef(true);
  const trialsRead = trialsReadBy(run);
  const newestBusyId = thread.reduce(
    (found, one) => (one.status === "busy" ? one.id : found),
    undefined,
  );
  const refs = useMemo(() => {
    const answered = thread.filter((one) => Array.isArray(one.answer));
    return assignAskRefs(
      answered.flatMap((one) => one.answer),
      report.refIndex,
    );
  }, [thread, report.refIndex]);

  const update = (turnId, fields) =>
    setThread((turns) =>
      turns.map((one) => (one.id === turnId ? { ...one, ...fields } : one)),
    );
  useEffect(() => {
    writeAskThread(runId, thread);
  }, [runId, thread]);
  // Collect what earlier panels left: an answer still coming lands here; a
  // turn still marked busy with nothing pending (the page reloaded) was cut
  // off.
  useEffect(() => {
    live.current = true;
    readAskThread(runId).forEach((one) => {
      if (one.status !== "busy") return;
      const coming = pending.get(turnKey(runId, one.id));
      if (coming)
        coming.then((fields) => live.current && update(one.id, fields));
      else update(one.id, { status: "error", error: ASK_INTERRUPTED });
    });
    return () => {
      live.current = false;
    };
    // Once per report: `update` only sets state.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId]);

  // `retryOf` asks a failed turn again in its place. The history sent is
  // the turns answered so far.
  const ask = async (question, retryOf) => {
    const asked = String(question || "")
      .trim()
      .slice(0, ASK_QUESTION_MAX);
    if (!asked || blocked) return;
    const turnId = retryOf || newTurnId();
    const history = askHistory(thread.filter((one) => one.id !== retryOf));
    const busy = {
      id: turnId,
      question: asked,
      status: "busy",
      startedAt: Date.now(),
    };
    setThread((turns) =>
      retryOf
        ? turns.map((one) => (one.id === retryOf ? busy : one))
        : turns.concat(busy),
    );
    if (!retryOf) setDraft("");
    const key = turnKey(runId, turnId);
    const coming = answerOf(executionId, runId, asked, history);
    pending.set(key, coming);
    const fields = await coming;
    if (pending.get(key) === coming) pending.delete(key);
    // The question was charged, so this run's report price, read from the
    // balance, is stale.
    client.invalidateQueries({ queryKey: runInsightsKeys.cost(executionId) });
    if (live.current) update(turnId, fields);
    else settleAskTurn(runId, turnId, fields);
  };

  const retry = (turn) => ask(turn.question, turn.id);

  return (
    <>
      {thread.length > 0 && (
        <Box
          component="section"
          aria-label="Questions about this run report"
          sx={{ mt: 3 }}
        >
          <Typography
            component="h3"
            sx={{ typography: "m3", fontWeight: 500, mb: 1 }}
          >
            Questions about this report
          </Typography>
          <Box
            component="ol"
            sx={{
              m: 0,
              p: 0,
              listStyle: "none",
              "& > li:not(:last-of-type)": {
                borderBottom: "1px solid",
                borderColor: "divider",
              },
            }}
          >
            {thread.map((turn) => (
              <Answer
                key={turn.id}
                turn={turn}
                refs={refs}
                reading={`${formatCount(trialsRead)} trials`}
                hint={turn.id === newestBusyId}
                onFollowUp={(followUp) => ask(followUp)}
                onRetry={() => retry(turn)}
                disabled={blocked}
              />
            ))}
          </Box>
        </Box>
      )}

      <Box
        sx={{
          position: "sticky",
          bottom: 0,
          mt: 3,
          pt: 1.5,
          bgcolor: "background.default",
        }}
      >
        <Box
          sx={{
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
          }}
        >
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mb: 0.75 }}
          >
            {disabledReason ||
              `Each question reads this report's ${formatCount(trialsRead)} trials`}
          </Typography>
          <Stack
            direction="row"
            useFlexGap
            flexWrap="wrap"
            gap={0.75}
            sx={{ mb: 1 }}
          >
            {SUGGESTIONS.map((s) => (
              <Chip
                key={s}
                size="small"
                variant="outlined"
                label={s}
                disabled={blocked}
                onClick={() => ask(s)}
              />
            ))}
          </Stack>
          <Stack direction="row" alignItems="center" spacing={1}>
            <Iconify
              icon="solar:magic-stick-3-linear"
              width={14}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <InputBase
              fullWidth
              value={draft}
              disabled={blocked}
              placeholder={`Ask anything about these ${formatCount(trialsRead)} trials`}
              inputProps={{
                maxLength: ASK_QUESTION_MAX,
                "aria-label": "Your question about this run report",
              }}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") ask(draft);
              }}
              sx={{ typography: "s1" }}
            />
            <IconButton
              size="small"
              aria-label="Ask"
              disabled={blocked || !draft.trim()}
              onClick={() => ask(draft)}
            >
              <Iconify icon="solar:arrow-up-linear" width={14} />
            </IconButton>
          </Stack>
        </Box>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
          Answers read only this report&apos;s trials · {templateTitle}
        </Typography>
      </Box>
    </>
  );
}

RunAskPanel.propTypes = {
  run: PropTypes.object.isRequired,
  executionId: PropTypes.string.isRequired,
  templateTitle: PropTypes.string.isRequired,
  disabledReason: PropTypes.string,
};
