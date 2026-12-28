import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Link, Stack, Tooltip, Typography } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { useLocation, useNavigate } from "react-router-dom";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
import { askExplanationOf } from "src/sections/topics/why/askWhy";
import {
  useWhyExplanations,
  useWhyInTopics,
} from "src/sections/topics/why/whyList";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { formatCount, hubUnitMeta } from "../instantEvalUnits";
import {
  LIVE_TASKS_KEY,
  stopLiveTask,
  useLiveQuestions,
  useLiveSplits,
  useLiveTaskCount,
} from "../useInstantEval";
import { SplitBar } from "./AskSplitBar";
import { topAnswer } from "./askFilter";
import { hintWhenCut } from "./askFormat";

// "Dec 12": the day a live question started answering.
const startDay = (value) => {
  const at = new Date(value || "");
  return Number.isNaN(at.getTime())
    ? null
    : at.toLocaleDateString("en-US", { month: "short", day: "numeric" });
};

/** The Live badge's tooltip, worded as the design does. */
function liveTip(noun, count, sampled, createdAt) {
  const day = startDay(createdAt);
  const since =
    count != null && day
      ? ` · ${formatCount(count, sampled)} since ${day}`
      : "";
  return `Answers every new ${noun} as it arrives${since}. Saved as an eval in Evals › Instant eval.`;
}

// One live question: its pulsing dot, how many answers it has saved, its
// answers bar with the Yes count, and Stop. The card opens the task, where
// its answers and logs are. A question whose answers have an explanation
// offers "Why?" beside its Live line, as the design does (only when one
// exists); it opens that explanation, whose first crumb comes back here.
function LiveCard({ task, onStop, stopping, canStop, why = null, split }) {
  const navigate = useNavigate();
  const location = useLocation();
  const { unitWord } = useInsightsHub();
  // Counted while it answers, and again every minute it stays shown.
  const { count, sampled } = useLiveTaskCount(task.taskId, {
    enabled: task.status === "running",
  });
  const noun = hubUnitMeta(task.unit, unitWord).noun;
  const running = task.status === "running";
  // One question: rows answered. Several: answers, a row giving one each.
  const word =
    task.questions > 1 ? (count === 1 ? "answer" : "answers") : "answered";
  const answered =
    count == null ? null : `${formatCount(count, sampled)} ${word}`;
  // The first question's answers, as a History card shows them.
  const item = split?.items?.[0];
  const counts = item ? split.counts?.[item.configId] : null;
  const open = () => navigate(`/dashboard/tasks/${task.taskId}`);
  return (
    <Box
      role="link"
      tabIndex={0}
      aria-label={`Open the live question: ${task.question}`}
      onClick={open}
      onKeyDown={(event) => {
        if (event.key === "Enter" && event.target === event.currentTarget)
          open();
      }}
      sx={{
        p: 1.5,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        cursor: "pointer",
        transition: "border-color 120ms",
        "&:hover": { borderColor: "border.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 2,
        },
      }}
    >
      <Typography
        variant="subtitle2"
        {...hintWhenCut(task.question)}
        sx={{
          display: "-webkit-box",
          WebkitLineClamp: 2,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
          minWidth: 0,
        }}
      >
        {task.question}
      </Typography>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1}
        sx={{ mt: 0.75, minWidth: 0 }}
      >
        <Stack direction="row" alignItems="center" spacing={0.75}>
          {/* Green and pulsing while it answers. */}
          <Tooltip
            title={liveTip(noun, count, sampled, task.createdAt)}
            arrow
            describeChild
          >
            <Box component="span" sx={{ display: "inline-flex" }}>
              <StatusBadge
                variant="dot"
                status={running ? "running" : "pending"}
                role={running ? "success" : undefined}
                label={
                  running
                    ? ["Live", answered].filter(Boolean).join(" · ")
                    : "Starting"
                }
                sx={{ fontVariantNumeric: "tabular-nums" }}
              />
            </Box>
          </Tooltip>
          {why && (
            <Link
              component="button"
              type="button"
              variant="s1"
              underline="hover"
              data-testid="ask-live-why"
              aria-label={`Why did the answers move: ${task.question}`}
              onClick={(event) => {
                event.stopPropagation();
                navigate(why.path, {
                  state: {
                    from: "ask",
                    back: `${location.pathname}${location.search}`,
                  },
                });
              }}
              onKeyDown={(event) => event.stopPropagation()}
            >
              Why?
            </Link>
          )}
        </Stack>
        <Tooltip
          title={
            !canStop
              ? VIEWER_CANT_RUN
              : !running
                ? "It can be stopped once it starts"
                : ""
          }
          arrow
        >
          <span>
            <Button
              size="small"
              color="inherit"
              disabled={!canStop || !running || stopping}
              aria-label={`${stopping ? "Stopping" : "Stop answering"}: ${task.question}`}
              onClick={(event) => {
                event.stopPropagation();
                onStop(task);
              }}
              onKeyDown={(event) => event.stopPropagation()}
            >
              {stopping ? "Stopping…" : "Stop answering"}
            </Button>
          </span>
        </Tooltip>
      </Stack>
      {item && counts && (
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 1 }}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <SplitBar item={item} counts={counts} hub />
          </Box>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
          >
            {topAnswer(item, counts, true)}
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

LiveCard.propTypes = {
  task: PropTypes.object.isRequired,
  onStop: PropTypes.func.isRequired,
  stopping: PropTypes.bool,
  canStop: PropTypes.bool,
  // The explanation of its answers to open: `{ path }`, or null.
  why: PropTypes.object,
  // Its answer split, as History reads a run (useLiveSplits), or none yet.
  split: PropTypes.object,
};

/**
 * The project's live questions in the rail, after Today's runs: each answers
 * every new row as it arrives. Hidden when there are none. The rail's Stack
 * spaces it from the groups around it.
 */
export default function AskLiveGroup({ projectId, query = "" }) {
  // The task list a page at a time, with Previous and Next: a live question
  // behind a page of stopped ones is still reached, and each card shown
  // reads its own count.
  const [paged, setPaged] = useState({ projectId, page: 0 });
  const page = paged.projectId === projectId ? paged.page : 0;
  const live = useLiveQuestions(projectId, { page });
  const queryClient = useQueryClient();
  const canRun = useCanStartRuns();
  const [stopping, setStopping] = useState(null);
  const [error, setError] = useState(null);
  const needle = query.trim().toLowerCase();
  const tasks = needle
    ? live.tasks.filter((task) => task.question.toLowerCase().includes(needle))
    : live.tasks;
  // The project's saved explanations, read once there is a live question,
  // for each card's "Why?".
  const whyOn = useWhyInTopics().on;
  const saved = useWhyExplanations(projectId, {
    enabled: whyOn && tasks.length > 0,
  });
  const whyOf = (task) => {
    const found = whyOn ? askExplanationOf(saved.data, task.taskId) : null;
    return found
      ? { path: paths.dashboard.insightsHub.why(projectId, found.id) }
      : null;
  };
  // Each card's answers bar and Yes count, read once for them all.
  const splits = useLiveSplits(projectId, { enabled: tasks.length > 0 });
  // The heading in the project's own unit ("session", "run" or "call").
  const { unitWord } = useInsightsHub();
  // Hidden only once the whole list was read with nothing live on it: a list
  // that couldn't be read says so, and one that goes on offers Next.
  if (!live.isError && !tasks.length && !live.hasMore && page === 0)
    return null;
  const turn = (next) => setPaged({ projectId, page: next });
  const stop = async (task) => {
    setStopping(task.taskId);
    setError(null);
    try {
      await stopLiveTask(task.taskId);
      enqueueSnackbar("Stopped. The answers so far are kept.");
    } catch (stopError) {
      setError(
        getSafeActionErrorMessage(stopError, "Couldn't stop it. Try again."),
      );
    } finally {
      // Read again either way: a Stop that failed on the way back may have
      // stopped it, and the task may have changed since it was listed.
      await queryClient.invalidateQueries({
        queryKey: [LIVE_TASKS_KEY, projectId],
      });
      setStopping(null);
    }
  };
  return (
    <Box component="section" aria-label="Always on">
      {/* Worded as the design does; spaced like the rail's day headings. */}
      <Tooltip
        title={`Answers every new ${unitWord || "row"}`}
        placement="right"
        describeChild
      >
        <Typography
          variant="s3"
          color="text.secondary"
          component="h2"
          fontWeight="fontWeightMedium"
          sx={{ display: "inline-block", mb: 0.75, letterSpacing: "0.02em" }}
        >
          Always on
        </Typography>
      </Tooltip>
      {error && (
        <Typography
          variant="caption"
          color="status.danger.fg"
          role="alert"
          component="p"
          sx={{ mb: 0.75 }}
        >
          {error}
        </Typography>
      )}
      {/* A read that failed says so; cards read before it stay. */}
      {live.isError && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ mb: tasks.length ? 0.75 : 0 }}
        >
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ flex: 1, minWidth: 0 }}
          >
            Live questions couldn&apos;t be loaded.
          </Typography>
          <Button size="small" color="inherit" onClick={() => live.refetch()}>
            Retry
          </Button>
        </Stack>
      )}
      {tasks.length ? (
        <Stack spacing={1}>
          {tasks.map((task) => (
            <LiveCard
              key={task.taskId}
              task={task}
              onStop={stop}
              stopping={stopping === task.taskId}
              canStop={canRun}
              why={whyOf(task)}
              split={splits[task.taskId]}
            />
          ))}
        </Stack>
      ) : (
        !live.isLoading &&
        !live.isError && (
          <Typography variant="caption" color="text.secondary" component="p">
            {needle
              ? "No live questions on this page match the search."
              : "No live questions on this page."}
          </Typography>
        )
      )}
      {(page > 0 || live.hasMore) && (
        <Stack direction="row" justifyContent="space-between" sx={{ mt: 1 }}>
          <Button
            size="small"
            color="inherit"
            disabled={page === 0}
            onClick={() => turn(page - 1)}
          >
            Previous
          </Button>
          <Button
            size="small"
            color="inherit"
            disabled={!live.hasMore}
            onClick={() => turn(page + 1)}
          >
            Next
          </Button>
        </Stack>
      )}
    </Box>
  );
}

AskLiveGroup.propTypes = {
  projectId: PropTypes.string.isRequired,
  // The rail's search: only live questions that match it are listed.
  query: PropTypes.string,
};
