import Section from "src/components/section";
import React, {
  Suspense,
  lazy,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  LinearProgress,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  Tab,
  Tooltip,
  Typography,
} from "@mui/material";
import { Link as RouterLink, useLocation, useNavigate } from "react-router-dom";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { CustomTabs } from "src/components/tabs/tabs";
import TraceDetailDrawerV2 from "src/components/traceDetail/TraceDetailDrawerV2";
import { TraceTopicContext } from "src/components/traceDetail/traceTopicContext";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import {
  HUB_TARGET,
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { splitWindow } from "src/sections/projects/observeScope";
import { askReportBack } from "src/sections/projects/Insights/reportSeedBanner";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import {
  TrackAsTopicMenuItems,
  useTrackAsTopicDone,
  useTrackAsTopicShown,
} from "src/sections/topics/explore/track/TrackAsTopicMenuItems";
import { ANSWER_TYPES, readOption } from "../instantEvalPayloads";
import { answerText, quoted } from "../instantEvalAnswers";
import {
  formatCount,
  formatWhen,
  hubUnitMeta,
  unitMeta,
} from "../instantEvalUnits";
import {
  AI_PROVIDERS_SETTINGS_PATH,
  AskBusy,
  AskKeyMissing,
  AskNoCredits,
  AskRefused,
  HISTORY_KEY,
  LiveTaskUnchecked,
  STOP_ONCE_STARTED,
  askError,
  canStopLiveTask,
  deleteAskRun,
  findContinuousTask,
  useInstantEvalHistory,
} from "../useInstantEval";
import KeepAnswering from "../results/KeepAnswering";
import { keepAnswering, stopAnswering } from "../results/liveAnswering";
import { useJevAvailability } from "../useJevAvailability";
import { CREDENTIAL_MODE } from "src/sections/develop-detail/Common/modelAccess";
import { AgreementChip, HubRunMenu, SplitCard } from "./AskOriginParts";
import { comparable } from "./askChange";
import { askedFromWords, namedProblem, runBack } from "./askOrigin";
import {
  agreement,
  useAskSplit,
  useRowTopic,
  useTopicsResolution,
} from "./useAskOrigin";
import { AskCrossTab, AskHeatmap, AskPatterns, AskTimeline } from "./viz";
import { matchesFilter } from "./viz/askSummary";
import {
  answerState,
  formatShares,
  problemAnswer as namedProblemAnswer,
  unwantedAnswer,
  withUnwanted,
} from "./viz/askAnswers";
import { InfoTip } from "./viz/vizParts";
import AskWhyLink from "src/sections/topics/why/AskWhyLink";
import { problemAnswer as trackProblemAnswer } from "src/sections/topics/explore/track/problemAnswer";
import AskChangeSplit from "./AskChangeSplit";
import AskChartBoundary from "./AskChartBoundary";
import AskRowsTable from "./AskRowsTable";
import { answerReason, runScopeWords, runTime } from "./askFormat";
import {
  answerFilter,
  answeredSplit,
  creditCount,
  creditWords,
  describeFilter,
  etaWords,
  rateWords,
  savedAnswerCount,
  sampleEstimate,
  sampleReadWords,
  boundWords,
  unansweredBounds,
  UNANSWERED_BOUND_SHARE,
} from "./askFilter";
import { MAX_HANDOVER } from "./askPopulation";
import { downloadRowsCsv, fetchRowIds, useAskRows } from "./useAskRows";
import {
  RERUNNABLE_STATES,
  SUMMARY_POLL_MS,
  isClosing,
  isNotFound,
  isUnavailable,
  markRunDeleted,
  runQueryFilter,
} from "./useAskRun";
import {
  GRID_LINK_MAX,
  answerGridLink,
  hubAskLink,
  rowsGridLink,
  sourceViewLink,
  sourceViewTitle,
  userPageLink,
} from "./askLinks";
import { useStepLeft } from "../../../TracesDrawer/useBackStep";

const TracesDrawer = lazy(() => import("../../../TracesDrawer/TracesDrawer"));

const CONTENT_WIDTH = 1180;
// So near the last loaded row an open session's screen has the next ones read.
const ROWS_AHEAD = 3;
// History read for the same question asked again, without its evaluators.
const NO_CONFIGS = {};

// An alert's reason takes the room beside its buttons. Where the buttons
// don't fit beside it they drop below it together, each label on one line;
// the reason stays beside its icon however narrow the page.
const ALERT_ACTIONS_WRAP = {
  flexWrap: "wrap",
  rowGap: 1,
  "& .MuiAlert-message": { flex: "1 1 min(320px, 100% - 40px)" },
  "& .MuiAlert-action": { flexShrink: 0, maxWidth: "100%" },
  "& .MuiAlert-action .MuiButton-root": { whiteSpace: "nowrap" },
};

const LIVE_STATES = new Set(["running", "preparing", "loading"]);
// Paused, or pausing while the answers already being read land.
const PAUSED_STATES = new Set(["paused", "pausing"]);
// Jev reading the run's rows; "loading" is the page, not the run.
const ANSWERING_STATES = new Set(["running", "preparing", "pausing"]);
// A live task that is answering new rows, or about to. This reads the status
// only; useInstantEval's isLiveTask also checks the run type and name.
const LIVE_TASK_STATES = new Set(["running", "pending"]);
const hasLiveStatus = (task) => LIVE_TASK_STATES.has(task?.status ?? "");
// The units a question can keep answering as a live eval.
const LIVE_UNITS = new Set(["traces", "spans", "sessions"]);
// Runs whose finish the hub has said, so a run started here says it once,
// even when it is already done by the time its page first reads it.
const finishAnnounced = new Set();

/**
 * A run that finished without one answer: every row it read failed (a
 * rejected key, say). It ran to the end, but it reads as failed.
 */
const answeredNothing = (run) =>
  run.status === "done" &&
  run.failed > 0 &&
  !savedAnswerCount(run.summary?.counts);

// "Stop this run? The 8 answers so far are kept; it can't be resumed."
const cancelWords = (answers) =>
  answers
    ? `Stop this run? The ${answers.toLocaleString()} ${answers === 1 ? "answer" : "answers"} so far ${answers === 1 ? "is" : "are"} kept; it can't be resumed.`
    : "Stop this run? Nothing has been answered yet, and it can't be resumed.";

// How a user question's answers are counted.
const USERS_VOTE_WORDS =
  "Each user counts once, with the most common answer across their answered sessions. Ties use the latest session among the tied answers and count as low-confidence. Unanswered sessions do not vote. Users wait while sessions are pending; a cancelled run uses only the sessions already answered. Confidence is the mean for sessions with the winning answer, scaled by its share of the sessions when tied.";

// Explain in Insights hands over at most this many of an answer's rows.
const EXPLAIN_SAMPLE = 300;

// A run the server can delete: one no longer being answered. Pause and Stop
// mark the task paused at once; a run still answering is paused or stopped
// first. A stalled run's task can still read as running, or have been resumed
// since: the server then refuses, and the run is read again to show where it
// stands. Delete never pauses or stops anything itself.
const DELETABLE_STATES = new Set([
  ...RERUNNABLE_STATES,
  "paused",
  "pausing",
  "stalled",
]);

/**
 * The answer Explain in Insights asks about: the one in focus, else the one
 * the question's origin or the question itself names as the answer you want
 * less of (the one the charts mark), else "No" for a Yes/No question, else
 * the most common category. `{answer, count}`, or null before anything is
 * answered.
 */
function problemAnswer(question, split, focusAnswer, originProblem) {
  const labels = split?.labels || [];
  const countOf = (answer) =>
    labels.find((entry) => entry.label === answer)?.count || 0;
  if (focusAnswer && !String(focusAnswer).startsWith("__"))
    return { answer: focusAnswer, count: countOf(focusAnswer) };
  if (!question) return null;
  const named = originProblem || namedProblemAnswer(question);
  if (named) return { answer: named, count: countOf(named) };
  if (question.answerType !== ANSWER_TYPES.CATEGORY)
    return { answer: "No", count: countOf("No") };
  const top = [...labels].sort((a, b) => b.count - a.count)[0];
  return top ? { answer: top.label, count: top.count } : null;
}

// "2 of 49 sessions done with both questions": with several questions a row
// is done once each has its answer, so the progress says so beside the
// answers to the question shown.
const doneWords = (questions) =>
  questions === 2 ? "done with both questions" : `done with all ${questions}`;

// The toast when a run seen answering finishes: "“Resolved?” · 53 sessions
// answered", or "3 questions · 53 sessions answered".
function finishedWords(run, unit) {
  const meta = unitMeta(unit);
  const questions = run.questions || [];
  const subject =
    questions.length > 1
      ? `${questions.length} questions`
      : questions[0]?.question
        ? quoted(questions[0].question)
        : null;
  const answered = `${run.answered.toLocaleString()}${
    run.answered < run.total ? ` of ${run.total.toLocaleString()}` : ""
  } ${run.total === 1 ? meta.noun : meta.plural} answered`;
  return [subject, answered].filter(Boolean).join(" · ");
}

// "Random 1,000 of 184,000" for a sample, else null: the rows it picked.
// Until they are picked it is the size asked for, "Picking 1,000 of …".
function sampleWords(run) {
  const sample = run.sample;
  const size = sample?.read ?? sample?.requested ?? run.total;
  if (!sample?.is_sample || !size) return null;
  const lead = run.summary?.preparing ? "Picking" : "Random";
  return `${lead} ${size.toLocaleString()} of ${formatCount(
    sample.population,
    sample.population_is_lower_bound,
  )}`;
}

// Answers a run lands before it says how long it has left (fewer on a run
// of fewer than 50 rows: a tenth of them).
const ETA_AFTER_ROWS = 5;

// What a run cost: the credits its answers used once it finished, else the
// estimate; null where nothing is billed.
function runCredits(run, finished = run.status === "done") {
  if (finished && run.creditsUsed != null) return creditCount(run.creditsUsed);
  return run.summary?.credits_estimate
    ? creditWords(run.summary.credits_estimate)
    : null;
}

function StatusLine({ run, unit, creating }) {
  const { inHub } = useInsightsHub();
  const meta = unitMeta(unit);
  const live = LIVE_STATES.has(run.status);
  const noun = (n) => (n === 1 ? meta.noun : meta.plural);
  // What a run reads in flight: a user question reads its users' sessions.
  const rowNoun = (n) =>
    unit === "users" ? (n === 1 ? "session" : "sessions") : noun(n);
  const settled = run.answered + run.failed;
  // The time left waits for a few answers: from the first one alone it is
  // a guess ("about 8 min" for a run that took 13 s).
  const etaReady =
    settled >= Math.min(ETA_AFTER_ROWS, Math.ceil(run.total / 10));
  const answersSaved = savedAnswerCount(run.summary?.counts);
  const questions = run.questions?.length || 1;
  const nothing = answeredNothing(run);
  const failedRows =
    run.failed > 0 && !nothing
      ? `${run.failed.toLocaleString()} ${run.failed === 1 ? "row" : "rows"} couldn't be fully answered`
      : null;
  // The page says why it couldn't be loaded.
  if (run.status === "error") return null;
  let text;
  if (creating) text = "Saving the question and starting Jev…";
  else if (run.status === "loading") text = "Loading the run…";
  else if (run.status === "preparing")
    text = `Picking the ${run.total.toLocaleString()} ${noun(run.total)} to read…`;
  else if (run.status === "stalled")
    // Its workflow went before it picked its rows: Resume picks them.
    text = run.summary?.preparing
      ? `This run was interrupted before it picked the ${run.total.toLocaleString()} ${noun(run.total)} to read`
      : `This run was interrupted before finishing: ${run.answered.toLocaleString()} of ${run.total.toLocaleString()} answered`;
  else if (run.status === "failed")
    text = !answersSaved
      ? "Failed before answering"
      : run.answered > 0
        ? `This run failed: ${run.answered.toLocaleString()} of ${run.total.toLocaleString()} answered. Run it again.`
        : `This run failed: ${answersSaved.toLocaleString()} ${answersSaved === 1 ? "answer" : "answers"} saved. Run it again.`;
  else if (nothing)
    text = `Couldn't answer any of the ${run.total.toLocaleString()} ${noun(run.total)}`;
  else if (run.status === "done")
    text = `${run.answered.toLocaleString()}${
      run.answered < run.total ? ` of ${run.total.toLocaleString()}` : ""
    } ${noun(run.total)} answered${runTime(run, " in ")}`;
  else if (run.status === "pausing") {
    const inFlight = run.summary?.in_flight ?? 0;
    text = `Pausing… ${inFlight.toLocaleString()} ${rowNoun(inFlight)} still being answered · ${settled.toLocaleString()} of ${run.total.toLocaleString()} read`;
  } else if (run.status === "paused")
    // Stopped while it was still picking its rows: Resume picks them.
    text = run.summary?.preparing
      ? `Paused before picking the ${run.total.toLocaleString()} ${noun(run.total)} to read`
      : `Paused · ${settled.toLocaleString()} of ${run.total.toLocaleString()} read`;
  else if (run.status === "running" && run.summary?.waiting_s)
    text = `Waiting for workers… no answer for ${Math.round(
      run.summary.waiting_s / 60,
    )} min · ${settled.toLocaleString()} of ${run.total.toLocaleString()} answered`;
  else if (run.status === "cancelled")
    // Stopped by the user from Stop; a run the system cut off is Interrupted.
    text = `Stopped · ${run.answered.toLocaleString()} of ${run.total.toLocaleString()} answered`;
  else
    text = [
      questions > 1
        ? `Answering · ${settled.toLocaleString()} of ${run.total.toLocaleString()} ${noun(run.total)} ${doneWords(questions)}`
        : `Answering ${settled.toLocaleString()} of ${run.total.toLocaleString()}`,
      run.rate ? rateWords(run.rate) : null,
      run.eta && etaReady ? etaWords(run.eta) : null,
      runTime(run, "running ") || null,
    ]
      .filter(Boolean)
      .join(" · ");
  const progress = run.total ? (settled / run.total) * 100 : 0;
  const finished = !live && !creating && run.status !== "loading";
  const credits = runCredits(run, finished);
  // Who started it, when and what it cost: a caption on Observe, the ⓘ
  // beside the status inside the hub.
  const startedBy = run.createdBy
    ? [
        `Started by ${run.createdBy.name || run.createdBy.email}`,
        run.startedAt ? formatWhen(run.startedAt) : null,
        credits,
      ]
        .filter(Boolean)
        .join(" · ")
    : null;
  const badge = (
    <StatusBadge
      variant="dot"
      status={
        run.status === "failed" || nothing
          ? "failed"
          : run.status === "stalled"
            ? "stalled"
            : live || creating
              ? "running"
              : run.status === "done"
                ? "completed"
                : run.status
      }
      role={run.status === "stalled" ? "warning" : undefined}
      aria-live="polite"
      title={[text, failedRows].filter(Boolean).join(" · ")}
      sx={{ fontVariantNumeric: "tabular-nums" }}
      label={
        <>
          {/* A status label is fg.secondary beside its dot (design
              system · status dot); red when the run answered nothing. */}
          <Box
            component="span"
            sx={{
              color:
                run.status === "failed" || nothing
                  ? "status.danger.fg"
                  : "text.secondary",
            }}
          >
            {text}
          </Box>
          {failedRows && run.status !== "loading" && (
            <Box component="span" sx={{ color: "status.danger.fg" }}>
              {` · ${failedRows}`}
            </Box>
          )}
        </>
      }
    />
  );
  return (
    <Stack spacing={0.75} sx={{ width: "100%" }}>
      {/* The run's state through the one status map; the line beside it
          says where it stands. A finished run is Completed, neutral even
          with rows it couldn't answer; only one that answered nothing is
          failed. */}
      {inHub && startedBy ? (
        <Stack direction="row" spacing={0.75} alignItems="center">
          {badge}
          <InfoTip tip={startedBy} name="Who started this run" />
        </Stack>
      ) : (
        badge
      )}
      {(live || creating || PAUSED_STATES.has(run.status)) && (
        <LinearProgress
          variant={
            creating || run.status === "preparing" || !run.total
              ? "indeterminate"
              : "determinate"
          }
          value={progress}
          color={PAUSED_STATES.has(run.status) ? "inherit" : "secondary"}
          aria-label="Answers so far"
          sx={{
            height: 4,
            borderRadius: "4px",
            bgcolor: "background.muted",
            // A paused run's bar takes its status dot's fill (paused: warning).
            ...(PAUSED_STATES.has(run.status) && {
              color: "status.warning.solid",
            }),
          }}
        />
      )}
      {run.createdBy && !inHub && (
        <Typography variant="caption" color="text.disabled">
          Started by {run.createdBy.name || run.createdBy.email}
          {run.startedAt ? ` · ${formatWhen(run.startedAt)}` : ""}
          {credits ? ` · ${credits}` : ""}
        </Typography>
      )}
    </Stack>
  );
}

StatusLine.propTypes = {
  run: PropTypes.object.isRequired,
  unit: PropTypes.string.isRequired,
  creating: PropTypes.bool,
};

// A question's tab: its number and words on one line, like the workspace
// tabs (the theme styles the tab and its selected state).
function QuestionTabLabel({ label }) {
  return (
    <Typography
      component="span"
      noWrap
      sx={{ typography: "s1", color: "inherit", maxWidth: 360 }}
    >
      {label}
    </Typography>
  );
}

QuestionTabLabel.propTypes = { label: PropTypes.string.isRequired };

// One big number and its word: "708 Yes".
function BigNumber({ value, label }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "baseline", gap: 0.75 }}
    >
      <Typography
        component="span"
        variant="l3"
        sx={{ fontWeight: 600, fontVariantNumeric: "tabular-nums" }}
      >
        {value.toLocaleString()}
      </Typography>{" "}
      <Typography component="span" variant="s1" color="text.secondary">
        {label}
      </Typography>
    </Box>
  );
}

BigNumber.propTypes = {
  value: PropTypes.number.isRequired,
  label: PropTypes.string.isRequired,
};

/**
 * Inside the hub the answers read as big numbers, "708 Yes  292 No  incl. 21
 * unsure": a Yes/No question counts each answer, a Categories question the
 * rows answered (each answer's count in its tooltip). Unsure answers are
 * already in those counts. What the numbers mean sits in the ⓘ (`detail`,
 * one line each), not in lines under them.
 */
function HubAnswerNumbers({ question, split, unsure, detail, extra }) {
  const yesNo = question.answerType !== ANSWER_TYPES.CATEGORY;
  const countOf = new Map(
    split.labels.map((entry) => [entry.label, entry.count]),
  );
  // Both answers of a Yes/No question, even one nobody gave; a label the
  // question no longer lists still shows when it was given.
  const labels = yesNo
    ? [
        ...new Set([
          ...(question.labels || []),
          ...split.labels.map((entry) => entry.label),
        ]),
      ]
    : [];
  return (
    <Stack
      direction="row"
      alignItems="baseline"
      flexWrap="wrap"
      useFlexGap
      columnGap={2.5}
      rowGap={0.5}
      role="group"
      aria-label="Answer summary"
    >
      {yesNo ? (
        labels.map((label) => (
          <BigNumber
            key={label}
            value={countOf.get(label) || 0}
            label={answerText(label)}
          />
        ))
      ) : (
        <Tooltip
          arrow
          describeChild
          title={split.labels
            .map(
              (entry) =>
                `${entry.count.toLocaleString()} ${answerText(entry.label)}`,
            )
            .join(" · ")}
        >
          <Box component="span" tabIndex={0} sx={{ cursor: "help" }}>
            <BigNumber value={split.answered} label="answered" />
          </Box>
        </Tooltip>
      )}
      {unsure > 0 && (
        <Tooltip
          arrow
          describeChild
          title="Already in the counts · confidence below 60%"
        >
          <Typography
            component="span"
            variant="s1"
            color="text.secondary"
            tabIndex={0}
            sx={{
              cursor: "help",
              borderBottom: "1px dotted",
              borderColor: "text.disabled",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            incl. {unsure.toLocaleString()} unsure
          </Typography>
        </Tooltip>
      )}
      {detail.length > 0 && (
        <Box component="span" sx={{ alignSelf: "center", display: "flex" }}>
          <InfoTip
            name="About these numbers"
            tip={
              <Stack spacing={0.5}>
                {detail.map((line) => (
                  <span key={line}>{line}</span>
                ))}
              </Stack>
            }
          />
        </Box>
      )}
      {extra}
    </Stack>
  );
}

HubAnswerNumbers.propTypes = {
  question: PropTypes.object.isRequired,
  split: PropTypes.object.isRequired,
  unsure: PropTypes.number.isRequired,
  detail: PropTypes.arrayOf(PropTypes.string).isRequired,
  // After the numbers: a disagreement with Topics, when there is one.
  extra: PropTypes.node,
};

// Pause, resume, stop and retry the failed rows of a run. A stopped run is
// over: it is asked again (Run again), not resumed or retried, so Stop asks
// first (`onCancel`); Pause is instant.
function RunControls({ run, onControl, onCancel, busy, retryElsewhere }) {
  const live = run.status === "running" || run.status === "preparing";
  const cancelled = run.status === "cancelled";
  const resumable = PAUSED_STATES.has(run.status) || run.status === "stalled";
  // A paused run with rows left is resumed first: a retry restarts the run,
  // which reads every row still unread (the server answers 409).
  const resumeFirst =
    PAUSED_STATES.has(run.status) && run.pending + run.notRead > 0;
  return (
    <Stack direction="row" spacing={1} alignItems="center">
      {live && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          startIcon={<Iconify icon="solar:pause-linear" width={14} />}
          onClick={() => onControl("pause")}
        >
          Pause
        </Button>
      )}
      {resumable &&
        (run.pending + run.notRead > 0 || run.status === "stalled") && (
          <Button
            size="small"
            variant="outlined"
            disabled={busy}
            startIcon={<Iconify icon="solar:play-linear" width={14} />}
            onClick={() => onControl("resume")}
          >
            Resume
          </Button>
        )}
      {(live || PAUSED_STATES.has(run.status)) && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          startIcon={<Iconify icon="solar:stop-circle-linear" width={14} />}
          onClick={onCancel}
        >
          Stop
        </Button>
      )}
      {run.failed > 0 &&
        !live &&
        !cancelled &&
        !retryElsewhere &&
        !resumeFirst && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={busy}
            startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
            onClick={() => onControl("retry_failed")}
          >
            Retry {run.failed.toLocaleString()}{" "}
            {run.failed === 1 ? "row" : "rows"}
          </Button>
        )}
    </Stack>
  );
}

RunControls.propTypes = {
  run: PropTypes.object.isRequired,
  onControl: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
  busy: PropTypes.bool,
  retryElsewhere: PropTypes.bool,
};

// The sample banner carries the retry when the rows Jev couldn't answer
// could move its estimate noticeably.
function bannerRetries(run, question, focusAnswer) {
  if (!run.sample?.is_sample || !(run.failed > 0)) return false;
  const estimate = sampleEstimate(run, question, focusAnswer);
  const bounds = estimate
    ? unansweredBounds(run, question, estimate.labels)
    : null;
  return Boolean(bounds && bounds.share > UNANSWERED_BOUND_SHARE);
}

function SampleBanner({ run, unit, question, focusAnswer, onControl, busy }) {
  const { inHub } = useInsightsHub();
  const meta = unitMeta(unit);
  const sample = run.sample;
  if (!sample?.is_sample) return null;
  const estimate = sampleEstimate(run, question, focusAnswer);
  const remaining = Math.max(0, sample.population - sample.requested);
  const live = run.status === "running" || run.status === "preparing";
  // A cancelled run reads no more and retries nothing: it is asked again.
  const cancelled = run.status === "cancelled";
  // A paused run with rows left is resumed before it retries or reads more:
  // either restarts the run, which reads every row still unread.
  const resumeFirst =
    PAUSED_STATES.has(run.status) && run.pending + run.notRead > 0;
  // Rows Jev couldn't answer: how far they could move the estimate.
  const bounds = estimate
    ? unansweredBounds(run, question, estimate.labels)
    : null;
  const wide = bounds && bounds.share > UNANSWERED_BOUND_SHARE;
  // How the sample reads: a paragraph on Observe, the estimate's ⓘ inside
  // the hub.
  const unanswered =
    bounds && !wide
      ? ` ${bounds.failed.toLocaleString()} couldn't be answered.`
      : "";
  const howRead = `${sampleReadWords(run, meta.plural)}, so shares are estimates for the whole view (ranges are 95% intervals). Counts on the charts are the rows read.${unanswered}`;
  return (
    <Section variant="panel">
      {/* The panel lays its children out one below the other, so the icon and
          the text share a row of their own. */}
      <Stack direction="row" alignItems="flex-start" spacing={1.5}>
        <Iconify
          icon="solar:graph-new-linear"
          width={18}
          sx={{ color: "text.secondary", flexShrink: 0, mt: 0.25 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {/* The estimate gets the whole width, so three answers fit one line. */}
          <Typography
            variant="body2"
            sx={{ fontWeight: 600, fontVariantNumeric: "tabular-nums" }}
          >
            {estimate
              ? estimate.parts.map((part, index) => (
                  <React.Fragment key={part}>
                    {index > 0 && " · "}
                    {/* Wrap between the answers, never inside one. */}
                    <Box component="span" sx={{ whiteSpace: "nowrap" }}>
                      {part}
                    </Box>
                  </React.Fragment>
                ))
              : "A random sample"}
            {inHub && (
              <Box
                component="span"
                sx={{ display: "inline-flex", ml: 0.75, verticalAlign: "-2px" }}
              >
                <InfoTip tip={howRead} name="How the sample reads" />
              </Box>
            )}
          </Typography>
          {wide && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.5}
              useFlexGap
              flexWrap="wrap"
              sx={{ mt: 0.5 }}
            >
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{
                  flex: 1,
                  minWidth: 260,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {boundWords(bounds, question)}
              </Typography>
              {run.failed > 0 && !cancelled && !resumeFirst && (
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled={busy || live}
                  startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                  onClick={() => onControl("retry_failed")}
                >
                  Retry {run.failed.toLocaleString()}{" "}
                  {run.failed === 1 ? "row" : "rows"}
                </Button>
              )}
            </Stack>
          )}
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            useFlexGap
            flexWrap="wrap"
            sx={{ mt: 0.25 }}
          >
            {!inHub && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ flex: 1, minWidth: 260 }}
              >
                {howRead}
              </Typography>
            )}
            {remaining > 0 && !cancelled && !resumeFirst && (
              <Stack
                direction="row"
                spacing={1}
                sx={{ mt: inHub ? 0.75 : undefined }}
              >
                {sample.next_size > 0 && sample.next_size < remaining && (
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={busy || live || !sample.can_extend}
                    title={live ? "When this run finishes" : undefined}
                    onClick={() =>
                      onControl("read_more", { more: sample.next_size })
                    }
                  >
                    Read {sample.next_size.toLocaleString()} more
                  </Button>
                )}
                <Button
                  size="small"
                  variant="outlined"
                  disabled={busy || live || !sample.can_extend}
                  title={live ? "When this run finishes" : undefined}
                  onClick={() => onControl("read_more", {})}
                >
                  Read all {sample.population.toLocaleString()}
                </Button>
              </Stack>
            )}
          </Stack>
        </Box>
      </Stack>
    </Section>
  );
}

SampleBanner.propTypes = {
  run: PropTypes.object.isRequired,
  unit: PropTypes.string.isRequired,
  question: PropTypes.object,
  focusAnswer: PropTypes.string,
  onControl: PropTypes.func.isRequired,
  busy: PropTypes.bool,
};

// Observe's ⋯; the hub's is HubRunMenu, as the design lists it.
function MoreMenu({ questions, onCopyLink }) {
  const [anchor, setAnchor] = useState(null);
  const navigate = useNavigate();
  const close = () => setAnchor(null);
  const editable = questions.filter((question) => question.templateId);
  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions"
        onClick={(event) => setAnchor(event.currentTarget)}
        sx={{ border: "1px solid", borderColor: "divider" }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {editable.map((question, index) => (
          <MenuItem
            key={question.configId}
            onClick={() => {
              close();
              navigate(`/dashboard/evaluations/${question.templateId}`);
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:pen-linear" width={16} />
            </ListItemIcon>
            <ListItemText>
              Edit evaluator{editable.length > 1 ? ` ${index + 1}` : ""}
            </ListItemText>
          </MenuItem>
        ))}
        <MenuItem
          onClick={() => {
            close();
            onCopyLink();
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:link-linear" width={16} />
          </ListItemIcon>
          <ListItemText>Copy link to this run</ListItemText>
        </MenuItem>
      </Menu>
    </>
  );
}

MoreMenu.propTypes = {
  questions: PropTypes.array.isRequired,
  onCopyLink: PropTypes.func.isRequired,
};

function SelectionBar({
  count,
  unit,
  label,
  onFindPatterns,
  patternsLocked = false,
  gridLink,
  gridHint,
  notice,
  onClear,
  hub = false,
}) {
  const meta = unitMeta(unit);
  // In the hub the bar reads as one line: "3 sessions · No: <question>".
  const shownLabel = hub && label ? `· ${label}` : label;
  return (
    <Box
      role="region"
      aria-label="Selected rows"
      sx={{
        // A strip along the bottom of the page: the charts and rows scroll
        // out under its edge, none is half behind a floating box.
        position: "sticky",
        bottom: 0,
        zIndex: 2,
        mx: -3,
        px: 3,
        py: 1,
        bgcolor: "background.paper",
        borderTop: "1px solid",
        borderColor: "divider",
        display: "flex",
        alignItems: "center",
        columnGap: 1,
        rowGap: 0.5,
        flexWrap: "wrap",
      }}
    >
      <Typography
        variant="body2"
        fontWeight={600}
        sx={{ fontVariantNumeric: "tabular-nums" }}
      >
        {count == null
          ? `Counting the ${meta.plural}…`
          : `${count.toLocaleString()} ${count === 1 ? meta.noun : meta.plural}`}
      </Typography>
      <Typography
        variant="body2"
        color="text.secondary"
        noWrap
        sx={{ flex: 1, minWidth: 0 }}
        title={label}
      >
        {shownLabel}
      </Typography>
      {onFindPatterns && (
        <Button
          size="small"
          variant="contained"
          color="primary"
          startIcon={<Iconify icon="solar:chart-square-linear" width={14} />}
          endIcon={
            patternsLocked ? (
              <EnterpriseMark compact sx={{ color: "inherit" }} />
            ) : undefined
          }
          onClick={onFindPatterns}
        >
          Find patterns
        </Button>
      )}
      {gridLink && (
        <Button
          size="small"
          variant="outlined"
          onClick={gridLink}
          startIcon={<Iconify icon="solar:filter-linear" width={14} />}
        >
          Show in Traces
        </Button>
      )}
      <Button size="small" onClick={onClear}>
        Clear
      </Button>
      {gridLink && gridHint && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ flexBasis: "100%" }}
        >
          {gridHint}
        </Typography>
      )}
      {notice && (
        <Typography
          variant="caption"
          color="text.primary"
          role="alert"
          sx={{ flexBasis: "100%" }}
        >
          {notice}
        </Typography>
      )}
    </Box>
  );
}

SelectionBar.propTypes = {
  count: PropTypes.number,
  unit: PropTypes.string.isRequired,
  label: PropTypes.string,
  onFindPatterns: PropTypes.func,
  patternsLocked: PropTypes.bool,
  gridLink: PropTypes.func,
  // What Show in Traces opens when it can't name the selected rows.
  gridHint: PropTypes.string,
  // Why a hand-off was refused (the selection is too big for it).
  notice: PropTypes.string,
  onClear: PropTypes.func.isRequired,
  // Mounted in the Insights hub.
  hub: PropTypes.bool,
};

/**
 * Why a session is open: the question in focus, its answer here and Jev's
 * reason for it.
 */
function OpenedAnswer({ record, question }) {
  const { state, answer } = answerState(record, question.configId);
  if (state === "waiting" || state === "reading") return null;
  const reason = answerReason(record, question.configId);
  return (
    <Box
      role="group"
      aria-label="The question it was opened from"
      sx={{ px: 2, py: 1, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Typography variant="s2" color="text.secondary" component="p">
        {question.question}
      </Typography>
      <Typography variant="s1" component="p" sx={{ mt: 0.25 }}>
        <Box component="span" sx={{ fontWeight: 600 }}>
          {answerText(answer)}
        </Box>
        {reason && ` · ${reason}`}
      </Typography>
    </Box>
  );
}

OpenedAnswer.propTypes = {
  record: PropTypes.object.isRequired,
  question: PropTypes.object.isRequired,
};

/**
 * The run a new question was made from, as that question's way back names
 * it: "The run on 420 sessions".
 */
function sourceRunLabel(run, meta) {
  const rows = run?.total || 0;
  if (!rows) return "The run";
  return `The run on ${rows.toLocaleString()} ${rows === 1 ? meta.noun : meta.plural}`;
}

/**
 * One Instant eval run, full page: the question, where Jev is (with pause,
 * resume, cancel and retry), what a sample estimates for the whole view, the
 * charts drawn from the server's counts, and the rows themselves, paged from
 * the server. Focusing an answer or selecting on a chart sets a filter that
 * narrows the table and the hand-offs, whatever the run's size.
 */
export default function AskRunView({
  projectId,
  run,
  unit,
  scope,
  creating,
  launched = false,
  onRunAgain,
  rerunning,
  needsEvaluator = false,
  runAgainConfirm,
  onCancelRunAgain,
  initialQuestion,
  onEditAsNew,
  onDeleted,
  onLiveSaved,
  change,
}) {
  const navigate = useNavigate();
  const runPlace = useLocation();
  const canRun = useCanStartRuns();
  // Every row answered, but the server has yet to close the run (it still
  // holds one of the organization's run slots): Run again waits for it.
  const closing = isClosing(run);
  // Run again needs Jev, as Ask does: without a key it is disabled and says
  // why, rather than failing after the press.
  const jev = useJevAvailability();
  const { inHub, unitWord } = useInsightsHub();
  const { user } = useSafeAuthContext();
  // The rows table, which a pattern's Show brings into view in the hub.
  const rowsRef = useRef(null);
  const meta = unitMeta(unit);
  // What a run reads: a user question reads its users' sessions.
  const rowNoun = unit === "users" ? "sessions" : meta.plural;
  // Its users' sessions are the most it can read, not a count.
  const upTo = unit === "users" ? "up to " : "";
  const { questions: runQuestions, records, summary } = run;
  // The bad answer the run's origin names, for its first question.
  const runProblem = namedProblem(run);
  // In the hub that question carries it, and any other the one it names
  // itself or its words point to, so the page's colours, estimate and links
  // all speak of one answer, the one its card marks.
  const questions = useMemo(
    () =>
      inHub
        ? runQuestions.map((item, index) =>
            withUnwanted(item, index === 0 ? runProblem : null),
          )
        : runQuestions,
    [inHub, runQuestions, runProblem],
  );
  const [focus, setFocus] = useState({
    configId: initialQuestion || null,
    answer: null,
  });
  // {filter, label} from a chart, or {ids, label} from a chart that still
  // selects rows by id (it has every row).
  const [selection, setSelection] = useState(null);
  const [opened, setOpened] = useState(null);
  const openedFrom = useRef(null);
  // The answer, and where it and the page around it began when a session was
  // opened from it.
  const answerRef = useRef(null);
  const [openedOver, setOpenedOver] = useState(null);
  useStepLeft("openSession");
  const [copied, setCopied] = useState(false);
  const [acting, setActing] = useState(false);
  const [actionError, setActionError] = useState(null);
  const [confirmMore, setConfirmMore] = useState(null);
  // Stop asks first: a stopped run can't be resumed.
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [handing, setHanding] = useState(false);
  // Why a hand-off of the selection was refused: {label, message}, shown
  // while that selection stays.
  const [refused, setRefused] = useState(null);

  // Focus the first question (or the one asked for) once the questions are
  // known.
  const firstConfigId =
    (initialQuestion &&
      questions.find((q) => q.configId === initialQuestion)?.configId) ||
    questions[0]?.configId ||
    null;
  useEffect(() => {
    setFocus((current) =>
      current.configId && questions.some((q) => q.configId === current.configId)
        ? current
        : { configId: firstConfigId, answer: null },
    );
  }, [firstConfigId, questions]);
  // Inside the hub each question has its own rail card: one opens the run
  // on its question.
  useEffect(() => {
    if (!initialQuestion) return;
    setFocus({ configId: initialQuestion, answer: null });
    setSelection(null);
  }, [initialQuestion]);

  const question =
    questions.find((item) => item.configId === focus.configId) || questions[0];
  const originNames = question === questions[0] ? runProblem : null;
  const live = run.status === "running" || run.status === "preparing";
  // While Stop asks, the answers it says are kept are counted again from
  // the moment it opens and every 2 s: they land in bursts, and a busy
  // server's summary is otherwise read only every 5 or 10 s.
  const askingCancel = confirmCancel && (live || run.status === "pausing");
  const { readNow } = run;
  useEffect(() => {
    if (!askingCancel || !readNow) return undefined;
    readNow();
    const timer = setInterval(readNow, SUMMARY_POLL_MS);
    return () => clearInterval(timer);
  }, [askingCancel, readNow]);
  const failedBeforeAnswering =
    run.status === "failed" && !savedAnswerCount(summary?.counts);
  // Every row failed: why (the reason its rows give), the fix and a retry
  // sit at the top, not only in each row's explanation.
  const nothingAnswered = answeredNothing(run);
  const failure = nothingAnswered ? summary?.failure : null;
  const running = live || Boolean(creating);
  const reads = question?.reads || run.reads;
  const split = question
    ? answeredSplit(question, summary?.counts?.[question.configId])
    : null;
  // Track as topic (the hub, with Topics live): the question in focus, the
  // answer in focus (else its "No"), and the topic the run asked about.
  const askedTopic = summary?.scope?.topic || null;
  const focusAnswer =
    question && focus.configId === question.configId ? focus.answer : null;
  // Only the problem answer becomes a topic: the one in focus, else the one
  // the page marks (as Explain in Insights reads it), else "No".
  const trackAnswer =
    question && question.answerType !== ANSWER_TYPES.CATEGORY
      ? trackProblemAnswer({
          focus: focusAnswer,
          origin: unwantedAnswer(question, originNames),
        })
      : focusAnswer;
  const focused = split?.labels.find((entry) => entry.label === trackAnswer);
  const trackTask = question
    ? {
        ...question,
        problem: trackAnswer
          ? { answer: trackAnswer, count: focused?.count || 0 }
          : undefined,
        topic: askedTopic
          ? {
              id: askedTopic.topic_id,
              name: askedTopic.name,
              lens: askedTopic.lens,
            }
          : undefined,
        // The topic's names for its Yes and No conversations, kept with the
        // run while it asks the question they name.
        trackNames: summary?.scope?.origin?.track,
      }
    : null;
  // Outside the hub no Topics settings are read for it.
  const trackProjectId = inHub ? projectId : null;
  const trackShown = useTrackAsTopicShown({
    projectId: trackProjectId,
    run,
    task: trackTask,
  });
  const trackDone = useTrackAsTopicDone({
    projectId: trackProjectId,
    run,
    task: trackTask,
  });
  const [trackAnchor, setTrackAnchor] = useState(null);
  const lowConfidence = Object.values(
    summary?.unsure?.[question?.configId] || {},
  ).reduce((sum, count) => sum + count, 0);
  const answerHeadline =
    split?.labels
      .filter((entry) => entry.count > 0)
      .map(
        (entry) => `${entry.count.toLocaleString()} ${answerText(entry.label)}`,
      ) || [];
  if (lowConfidence > 0)
    answerHeadline.push(`${lowConfidence.toLocaleString()} low-confidence`);
  // With several questions the headline is one question's answers, while
  // the progress counts rows done with every question: it says which
  // question it counts, and how many rows that one has answered.
  const countsFor =
    questions.length > 1 && split
      ? `These counts are for question ${
          questions.indexOf(question) + 1
        }: ${split.answered.toLocaleString()} of ${run.total.toLocaleString()} ${
          run.total === 1 ? meta.noun : meta.plural
        } answered${live || PAUSED_STATES.has(run.status) ? " so far" : ""}.`
      : null;
  // Inside the hub the numbers stand alone; what they mean sits in their ⓘ:
  // each answer's share (shown side by side, so they add up to 100%), which
  // question they count, and how a user's answer is decided.
  const splitShares = split
    ? formatShares(
        split.labels.map((entry) => entry.count),
        split.answered,
      )
    : [];
  const numbersDetail =
    inHub && split
      ? [
          split.answered > 0 &&
            `${split.labels
              .map(
                (entry, at) => `${splitShares[at]} ${answerText(entry.label)}`,
              )
              .join(" · ")} · ${split.answered.toLocaleString()} answered`,
          countsFor,
          unit === "users" && USERS_VOTE_WORDS,
        ].filter(Boolean)
      : [];
  // Where the question came from (kept with the run): the way back, the
  // split by version a change explanation asked for, and for a sample of a
  // "did it resolve?" question, how it stands against Topics.
  const origin = summary?.scope?.origin || null;
  // A topic's run that kept no origin (seeded, or from before origins were
  // kept) still goes back to its topic.
  const cameFrom = inHub
    ? runBack(origin, askedTopic, (lens, topicId) =>
        paths.dashboard.insightsHub.topic(projectId, lens, topicId),
      )
    : null;
  // A change explanation is named apart, beside the way back to Ask.
  const explanation = origin?.kind === "why" ? cameFrom : null;
  const back = explanation ? null : cameFrom;
  // The answer you want less of, for the charts' colours, red ring and tones,
  // or none (a neutral question). Outside the hub only what the run's origin
  // names or checks marks one.
  const problem =
    inHub || origin?.check === "resolution"
      ? unwantedAnswer(question, originNames)
      : originNames;
  const runDone = run.status === "done";
  const versionSplit = useAskSplit({
    projectId,
    taskId: run.taskId,
    tz: run.tz,
    origin: inHub ? origin : null,
    done: runDone,
  });
  // As SplitCard decides it: a Yes/No question, answered on both sides.
  const splitCardShown =
    comparable(versionSplit) &&
    Boolean(question) &&
    question.answerType !== ANSWER_TYPES.CATEGORY &&
    [versionSplit.with, versionSplit.without].every(
      (side) =>
        answeredSplit(question, side.answers?.[question.configId]).answered > 0,
    );
  const sampled = Boolean(run.sample?.is_sample);
  const topicsRate = useTopicsResolution({
    projectId,
    origin,
    window: run.window,
    topic: askedTopic,
    enabled: inHub && sampled && runDone,
  });
  const yesCount = split?.labels.find((entry) => entry.label === "Yes")?.count;
  const agreed =
    topicsRate && split && question?.answerType !== ANSWER_TYPES.CATEGORY
      ? agreement({
          yes: yesCount || 0,
          answered: split.answered,
          topics: topicsRate.value,
        })
      : null;
  if (agreed && !agreed.differs)
    numbersDetail.push(
      `Agrees with Topics: ${(agreed.yes * 100).toFixed(1)}% Yes vs ${(agreed.topics * 100).toFixed(1)}% resolved, give or take ${agreed.margin.toFixed(1)} points.`,
    );
  // How long it took, what it cost and who started it, when: "Took 41 s ·
  // 2.9 credits. Started by Ana, Dec 19, 1:38 AM."
  if (inHub && split) {
    const cost = [
      run.status === "done" ? runTime(run, "Took ") : "",
      runCredits(run),
    ].filter(Boolean);
    const who = run.createdBy?.name || run.createdBy?.email;
    const when = run.startedAt ? `, ${formatWhen(run.startedAt)}` : "";
    const starter = who ? `Started by ${who}${when}.` : null;
    const line = [cost.length ? `${cost.join(" · ")}.` : null, starter]
      .filter(Boolean)
      .join(" ");
    if (line) numbersDetail.push(line);
  }
  // Inside the hub the answer type is a chip beside the question.
  const answerTypeChip =
    inHub && question
      ? question.answerType === ANSWER_TYPES.CATEGORY
        ? `Categories · ${question.labels.length}`
        : "Yes / No"
      : null;
  const metaLine = [
    !inHub &&
      question &&
      (question.answerType === ANSWER_TYPES.CATEGORY
        ? `${question.labels.length} categories`
        : "Yes / No"),
    sourceViewTitle(unit),
    runScopeWords(scope?.label || summary?.scope?.label, run.window),
    (inHub && sampleWords(run)) ||
      (run.total
        ? `${run.total.toLocaleString()} ${run.total === 1 ? meta.noun : meta.plural}`
        : null),
    // A user question counts users; it also read their sessions.
    unit === "users" &&
      summary?.sessions_read != null &&
      `${summary.sessions_read.toLocaleString()} sessions read`,
    reads && `Jev reads ${readOption(unit, reads).label.toLowerCase()}`,
  ].filter(Boolean);

  // What the table and the hand-offs read: a chart's selection, then the
  // answer in focus on the legend, then every row.
  const idSelection = selection?.ids ? selection : null;
  const filter = idSelection
    ? null
    : selection?.filter ||
      answerFilter(focus.answer ? focus.configId : null, focus.answer);
  const filterLabel = selection
    ? selection.label || describeFilter(selection.filter, questions)
    : focus.answer && question
      ? `${answerText(focus.answer)} · ${question.question}`
      : null;
  // The selection bar's words: in the hub an answer in focus reads
  // "No: <question>", after the count.
  const barLabel =
    inHub && !selection && focus.answer && question
      ? `${answerText(focus.answer)}: ${question.question}`
      : filterLabel;
  const clearFilter = () => {
    setSelection(null);
    setFocus((current) => ({ ...current, answer: null }));
  };
  const handoverNotice =
    refused && refused.label === filterLabel ? refused.message : null;
  const refuse = (message) => setRefused({ label: filterLabel, message });

  // Rows read from the server; while a run is live they are read again as
  // answers land.
  const version = live ? run.answered + run.failed : "done";
  const rows = useAskRows({
    projectId,
    taskId: run.taskId,
    unit,
    tz: run.tz,
    filter,
    version,
    enabled: Boolean(summary) && !idSelection,
  });
  const selectedRecords = useMemo(() => {
    if (!idSelection || !records) return null;
    const ids = new Set(idSelection.ids);
    return records.filter((record) => ids.has(record.id));
  }, [idSelection, records]);
  const tableRows = selectedRecords || rows.rows;
  const tableTotal = selectedRecords ? selectedRecords.length : rows.total;
  // While a new selection's rows are read, the total held is the last
  // selection's (the whole run's, on a first click): it is not this one's.
  const tableCounting = !selectedRecords && rows.isPlaceholder;

  const openRow = (id) => {
    const record =
      tableRows.find((item) => item.id === id) ||
      (records || []).find((item) => item.id === id);
    if (!record) return;
    if (unit === "users") {
      const userId = record.user_id || record.label;
      if (userId)
        navigate(
          userPageLink(userId, { window: run.window, time: record.time }),
        );
      return;
    }
    setOpened(record);
  };
  // The session's screen is gone with its row, so the focus is given back
  // here: to what was pressed in the page.
  const openFromPage = (id) => {
    openedFrom.current = document.activeElement;
    const answer = answerRef.current;
    const page = answer?.closest("[data-ask-page]") ?? answer;
    if (page)
      setOpenedOver({
        left: page.getBoundingClientRect().left,
        words: answer.getBoundingClientRect().left,
      });
    openRow(id);
  };
  const closeSession = () => {
    setOpened(null);
    openedFrom.current?.focus?.({ preventScroll: true });
  };
  // Inside the hub a session or trace opened from its answer shows its
  // topic (a trace's where Topics counts traces: an agent's runs).
  const openedTopic = useRowTopic({
    projectId,
    rowId: opened?.id,
    enabled: inHub && (unit === "sessions" || unit === "traces"),
  });
  const openedTopicChip = openedTopic
    ? {
        name: openedTopic.name,
        href: paths.dashboard.insightsHub.topic(
          projectId,
          openedTopic.lens,
          openedTopic.topic_id,
        ),
      }
    : undefined;
  // Next / Previous in the drawer walk the table's rows in their order. One
  // opened from its square can be past the rows the table has read: then they
  // walk the squares, newest first as the table is, that the table's filter
  // takes in.
  const isOpened = (item) => item.id === opened?.id;
  const inTable = tableRows.some(isOpened);
  const squares =
    opened && !inTable && records
      ? records.filter((record) => matchesFilter(record, filter))
      : null;
  const walked = squares?.some(isOpened) ? squares : tableRows;
  const openedAt = opened ? walked.findIndex(isOpened) : -1;
  const stepTo = (offset) => {
    const record = walked[openedAt + offset];
    if (record) setOpened(record);
  };
  // A session's screen goes through them itself: "3 of 40".
  const besideOpened = (offset) =>
    openedAt >= 0 ? walked[openedAt + offset] : undefined;
  // It goes on past the rows that are loaded: the next ones are read as it
  // comes near their end, and until they are here the way on is not known.
  const isLast = openedAt >= 0 && openedAt === walked.length - 1;
  const nearLast = openedAt >= 0 && openedAt >= walked.length - ROWS_AHEAD;
  const { loadMore: loadMoreRows } = rows;
  const readsOn =
    unit === "sessions" &&
    inTable &&
    nearLast &&
    !selectedRecords &&
    !rows.isPlaceholder &&
    rows.hasMore;
  useEffect(() => {
    if (readsOn && !rows.isFetchingMore) loadMoreRows();
    // Once for each step: a page that failed is asked for again by the next
    // one or by the table's own button, not over and over.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [readsOn, openedAt, tableRows.length, loadMoreRows]);
  const sessionWalk = {
    index: isLast && readsOn && rows.isFetchingMore ? null : openedAt,
    total:
      walked === tableRows
        ? Math.max(tableTotal ?? 0, tableRows.length)
        : walked.length,
    prevId: besideOpened(-1)?.id ?? null,
    nextId: besideOpened(1)?.id ?? null,
    nameAt: (offset) =>
      String(besideOpened(offset)?.excerpt || "").slice(0, 80),
    onOpen: openRow,
  };

  const control = async (action, options = {}) => {
    setActing(true);
    setActionError(null);
    try {
      await run.control(action, options);
      setConfirmMore(null);
    } catch (error) {
      const known = askError(error);
      if (known.name === "AskNeedsConfirm")
        setConfirmMore({
          ...options,
          rows: known.rows,
          credits: known.credits,
        });
      else if (known instanceof AskNoCredits)
        // Resume, retry and read more are refused past the credit cap.
        setActionError(
          <>
            {known.message}{" "}
            <Link component={RouterLink} to={paths.dashboard.settings.billing}>
              Open billing
            </Link>
          </>,
        );
      else if (known instanceof AskKeyMissing)
        // Resume, retry and read more need Jev's TypeSafe key, as a start does.
        setActionError(
          <>
            {known.message}{" "}
            <Link component={RouterLink} to={known.settingsPath}>
              Open AI Providers
            </Link>
          </>,
        );
      else
        setActionError(
          known instanceof AskBusy || known instanceof AskRefused
            ? known.message
            : getSafeActionErrorMessage(error, "That didn't work. Try again."),
        );
    } finally {
      setActing(false);
    }
  };

  // The rows a hand-off names, by id, up to `cap`. A bigger selection is
  // refused (null), never cut short or swapped for the run's whole view.
  const handOverRows = async (cap) => {
    if (selectedRecords)
      return selectedRecords.length <= cap ? selectedRecords : null;
    if (!tableCounting && tableTotal != null && tableTotal > cap) return null;
    const rows = await fetchRowIds({
      projectId,
      taskId: run.taskId,
      tz: run.tz,
      filter,
      limit: cap + 1,
      unit,
    });
    return rows.length <= cap ? rows : null;
  };

  // A new Insights report over these rows: why they got `answer`, or with
  // none, what they have in common.
  const reportLink = (rows, answer, label) => {
    const noun = rows.length === 1 ? meta.noun : meta.plural;
    const subject = rows.length === 1 ? `this ${noun}` : `these ${noun}`;
    return insightsReportLink(
      projectId,
      {
        unit,
        population: rows.map((record) => ({
          id: record.id,
          time: record.time || "",
          user_id: record.user_id || "",
        })),
        question: answer
          ? `Why did ${subject} get ${quoted(answerText(answer))} for ${quoted(question.question)}?`
          : `What do ${subject} have in common?`,
        label,
        source: `Instant eval: ${question.question}`,
        ...(summary?.window?.from &&
          summary?.window?.to && {
            sourceWindow: [summary.window.from, summary.window.to],
          }),
        // In the hub the report says it came from these answers, with the
        // way back to them.
        ...(inHub && {
          back: askReportBack(runPlace, question.question),
        }),
      },
      inHub ? { target: HUB_TARGET } : undefined,
    );
  };

  // Insights is Enterprise: without it, Find patterns opens its gate rather
  // than reading the rows first.
  const insightsDenied = useFeatureDenied(CAPABILITY.INSIGHTS);
  const findPatterns =
    unit === "spans" || !tableTotal || !question
      ? null
      : insightsDenied
        ? () =>
            navigate(
              inHub
                ? hubPath(projectId, HUB_TABS.REPORTS)
                : `/dashboard/observe/${projectId}/insights`,
            )
        : async () => {
            setRefused(null);
            setHanding(true);
            try {
              const rows = await handOverRows(MAX_HANDOVER);
              if (!rows) {
                refuse(
                  `Narrow the selection to ${MAX_HANDOVER.toLocaleString()} ${meta.plural} or fewer to find patterns.`,
                );
                return;
              }
              navigate(
                reportLink(
                  rows,
                  focus.answer,
                  filterLabel || question.question,
                ),
              );
            } catch (error) {
              setActionError(
                getSafeActionErrorMessage(error, "The rows couldn't be read."),
              );
            } finally {
              setHanding(false);
            }
          };

  // Explain in Insights (the hub's third tab): a new report on why the rows
  // got the problem answer, over up to EXPLAIN_SAMPLE of them.
  const explained = inHub
    ? problemAnswer(
        question,
        split,
        focus.configId === question?.configId ? focus.answer : null,
        problem,
      )
    : null;
  const explainAnswer = async () => {
    setActionError(null);
    if (insightsDenied) {
      navigate(
        inHub
          ? hubPath(projectId, HUB_TABS.REPORTS)
          : `/dashboard/observe/${projectId}/insights`,
      );
      return;
    }
    setHanding(true);
    try {
      const rows = await fetchRowIds({
        projectId,
        taskId: run.taskId,
        tz: run.tz,
        filter: answerFilter(question.configId, explained.answer),
        limit: EXPLAIN_SAMPLE,
        unit,
      });
      if (!rows.length) {
        setActionError("No rows have this answer yet.");
        return;
      }
      const label = [
        answerText(explained.answer),
        question.question,
        explained.count > rows.length
          ? `${rows.length.toLocaleString()} of ${explained.count.toLocaleString()}`
          : null,
      ]
        .filter(Boolean)
        .join(" · ");
      navigate(reportLink(rows, explained.answer, label));
    } catch (error) {
      setActionError(
        getSafeActionErrorMessage(error, "The rows couldn't be read."),
      );
    } finally {
      setHanding(false);
    }
  };

  // The hub ⋯'s Explain item; spans have no report.
  const explain = explained
    ? {
        label: `Explain ${quoted(answerText(explained.answer))} in Insights`,
        onClick: explainAnswer,
        disabled: unit === "spans" || !explained.count || handing,
        title:
          unit === "spans"
            ? "Reports read traces, sessions and users"
            : !explained.count
              ? "No rows have this answer yet"
              : `A new report on up to ${EXPLAIN_SAMPLE} of these rows`,
      }
    : null;
  const deletable = DELETABLE_STATES.has(run.status);

  // An answer in focus is shown in Traces from the selection bar, which
  // names the rows first and falls back to this filter only past one link.
  const showInTraces =
    unit === "traces" && question && focus.answer
      ? answerGridLink({
          projectId,
          question,
          answer: focus.answer,
          window: run.window,
        })
      : null;

  // A selection names its rows, up to what one link holds. Past that, the
  // answer in focus on a trace run is still a filter of the Traces list
  // itself; that filter lists every trace its evaluator answered that way in
  // the window, other runs' included, so the bar says so.
  const answerOnly = Boolean(showInTraces && !selection);
  const tracesByFilter =
    answerOnly &&
    !tableCounting &&
    tableTotal != null &&
    tableTotal > GRID_LINK_MAX;
  const showSelectionInTraces =
    unit === "users"
      ? null
      : async () => {
          setRefused(null);
          try {
            const rows = await handOverRows(GRID_LINK_MAX);
            const link = rows
              ? rowsGridLink(projectId, unit, rows)
              : answerOnly
                ? showInTraces
                : null;
            if (link) navigate(link);
            else if (!rows)
              refuse(
                `Narrow the selection to ${GRID_LINK_MAX.toLocaleString()} ${meta.plural} or fewer to show it in Traces.`,
              );
          } catch (error) {
            setActionError(
              getSafeActionErrorMessage(error, "The rows couldn't be read."),
            );
          }
        };

  // "Link copied" only once the clipboard took it. Without a clipboard (a
  // page served over plain http), or when the browser refuses, the address
  // bar has the link.
  const copyLink = async () => {
    setCopied(false);
    // A copy that works never sits beside an earlier failure's alert.
    setActionError(null);
    const clipboard = globalThis.navigator?.clipboard;
    try {
      if (!clipboard?.writeText) throw new Error("No clipboard");
      await clipboard.writeText(globalThis.location.href);
      setCopied(true);
    } catch {
      setActionError(
        "The link couldn't be copied here. Copy it from the address bar.",
      );
    }
  };

  // Keep answering reads the run's view filters: those it was started with
  // here, else those the server kept with it. Rows handed over by id, and a
  // topic's units, have no view to keep answering.
  const askedFilters = scope?.filters ?? summary?.scope?.filters ?? null;
  const liveFilters =
    summary?.scope?.ids?.length || askedTopic ? null : askedFilters;

  // Inside the hub, a live task already answering these questions over this
  // view shows as a Live dot. Trace, span and session runs have live tasks.
  const configIds = questions.map((item) => item.configId);
  // Filters read back from the server are already bound to whoever started
  // the run, so another member reading it sees that person's live task.
  const liveFiltersBound = scope?.filters == null;
  const liveUnit = LIVE_UNITS.has(unit);
  // Whose "My annotations" the run's filters mean: the member who started
  // it, or this user until the run says. The Live dot and Keep answering
  // both look up the live task for this one person.
  const startedBy = run.createdBy?.id ?? user?.id;
  const liveLookup =
    inHub &&
    liveUnit &&
    Boolean(liveFilters) &&
    configIds.length > 0 &&
    configIds.every(Boolean);
  const liveTask = useQuery({
    queryKey: [
      "instant-eval-live-task",
      projectId,
      unit,
      runQuestions,
      liveFilters,
      liveFiltersBound,
      startedBy ?? null,
    ],
    enabled: liveLookup,
    // A session run's live task is found as a trace or span run's is: the
    // task list reads session tasks too.
    queryFn: async () =>
      (await findContinuousTask({
        projectId,
        items: runQuestions,
        scopeFilters: liveFilters,
        unit,
        userId: startedBy,
        bound: liveFiltersBound,
        accept: hasLiveStatus,
      })) ?? null,
    staleTime: 60_000,
    retry: false,
  });
  const answeredLive = inHub && hasLiveStatus(liveTask.data);
  // The Live dot's tooltip: "Keeps answering every new session since Dec 16,
  // 1:38 AM".
  const liveSince = liveTask.data?.created_at;
  const since = liveSince ? ` since ${formatWhen(liveSince)}` : "";
  const liveTip = `Keeps answering every new ${meta.noun}${since}`;
  // The hub's Keep answering, in the run's ⋯ as the design has it: starts
  // the live task (resuming a stopped match), or once it answers, stops it.
  // The toast says where it is saved, and the rail's live group hears of it.
  const [keepBusy, setKeepBusy] = useState(false);
  const keepAsks =
    questions.length > 1
      ? `these ${questions.length} questions`
      : "this question";
  const managedMode = jev.mode === CREDENTIAL_MODE.MANAGED;
  const keepBill =
    run.creditsUsed != null
      ? managedMode
        ? " Every answer is billed as one eval run plus model usage from your Future AGI credits."
        : " Every answer is billed as one eval run."
      : managedMode
        ? " Model usage is billed to your Future AGI credits."
        : "";
  // A session is answered once, the next time it has activity.
  const keepWhat =
    unit === "sessions"
      ? `Jev will answer ${keepAsks} for each session that matches this view's filters the next time it has activity, including sessions that started earlier. Each session is answered once; later turns don't change its answer.${keepBill}`
      : `Jev will answer ${keepAsks} for every new ${meta.noun} that matches this view's filters.${keepBill}`;
  // A live question answers with Jev, so it waits for the organization's
  // own AI key, as Run again does.
  const keepBlocked =
    !jev.isLoading && !jev.available
      ? jev.reason ||
        "Jev runs on your own AI key: add it in Settings › AI Providers to start."
      : null;
  const startKeep = async () => {
    setKeepBusy(true);
    try {
      const taskId = await keepAnswering({
        projectId,
        unit,
        items: runQuestions,
        scopeFilters: liveFilters,
        userId: startedBy,
        signedInId: user?.id,
      });
      if (!taskId) throw new Error("unconfirmed");
      await liveTask.refetch();
      onLiveSaved?.(taskId);
      const asked = questions[0]?.fullQuestion || questions[0]?.question || "";
      enqueueSnackbar(
        `Keeps answering every new ${meta.noun}. Saved as the eval “${asked}” in Evals › Instant eval; this run shows a live dot.`,
        {
          variant: "success",
          action: () => (
            <Button
              color="inherit"
              size="small"
              onClick={() => navigate(`/dashboard/tasks/${taskId}`)}
            >
              View task
            </Button>
          ),
        },
      );
    } catch (error) {
      enqueueSnackbar(
        error instanceof LiveTaskUnchecked
          ? error.message
          : "Couldn't save the live eval. Check Tasks before trying again.",
        { variant: "error" },
      );
    } finally {
      setKeepBusy(false);
    }
  };
  const stopKeep = async () => {
    if (!liveTask.data?.id) return;
    setKeepBusy(true);
    try {
      const stopped = liveTask.data.id;
      await stopAnswering(stopped);
      await liveTask.refetch();
      onLiveSaved?.(stopped);
      enqueueSnackbar(
        `Stopped. New ${meta.plural} are no longer answered. The answers so far stay here.`,
        { variant: "success" },
      );
    } catch {
      enqueueSnackbar("Couldn't stop the live eval. Try again.", {
        variant: "error",
      });
      // Read it again: it may have moved on (or the stop took effect).
      await liveTask.refetch();
    } finally {
      setKeepBusy(false);
    }
  };

  // Inside the hub, a run seen answering, or started here, says so once when
  // it finishes. A run opened already finished, or one that answered
  // nothing, doesn't.
  const finishSeen = useRef({ taskId: run.taskId, answering: false });
  const finishedText = run.status === "done" ? finishedWords(run, unit) : null;
  const finishedEmpty =
    run.status === "done" && (answeredNothing(run) || !run.answered);
  useEffect(() => {
    if (!inHub) return;
    if (finishSeen.current.taskId !== run.taskId)
      finishSeen.current = { taskId: run.taskId, answering: false };
    const seen = finishSeen.current;
    if (ANSWERING_STATES.has(run.status)) seen.answering = true;
    else if (
      run.status === "done" &&
      (seen.answering ||
        (launched && run.taskId && !finishAnnounced.has(run.taskId)))
    ) {
      seen.answering = false;
      if (run.taskId) finishAnnounced.add(run.taskId);
      if (!finishedEmpty) enqueueSnackbar(finishedText, { variant: "success" });
    }
  }, [inHub, launched, run.taskId, run.status, finishedText, finishedEmpty]);

  // Charts: the server's counts always; every row as well when there are
  // few enough to draw one square each.
  const onSelect = (selected, label) => {
    if (Array.isArray(selected)) setSelection({ ids: selected, label });
    else if (selected) setSelection({ filter: selected, label });
    else setSelection(null);
  };
  const chartProps = {
    summary,
    records: records || undefined,
    questions,
    focus,
    onFocus: (next) => {
      setFocus(next);
      setSelection(null);
    },
    onSelect,
    onOpen: openFromPage,
    running,
    window: run.window,
    unit,
    problemAnswer: problem,
  };

  // A user question exports its users, or with `sessions` their sessions.
  const exportCsv = async ({ sessions = false } = {}) => {
    try {
      await downloadRowsCsv({
        projectId,
        taskId: run.taskId,
        tz: run.tz,
        filter,
        sessions,
        name: `instant-eval-${(question?.question || "answers")
          .slice(0, 40)
          .replace(/[^\w]+/g, "-")}${sessions ? "-sessions" : ""}.csv`,
      });
    } catch (error) {
      setActionError(getSafeActionErrorMessage(error, "The export failed."));
    }
  };

  // Inside the hub, a "did it resolve?" question asked of the rows in view
  // leads to the same question on a random 1,000: the run already asked
  // (newest first), else a new one.
  const resolutionInView =
    inHub && origin?.check === "resolution" && !sampled && runDone;
  const firstQuestion = questions[0];
  const sameQuestion = useInstantEvalHistory(projectId, NO_CONFIGS, {
    enabled: resolutionInView && Boolean(firstQuestion?.question),
    search: firstQuestion?.question || "",
  });
  const asksTheSame = (entry) => entry.question === firstQuestion?.question;
  const isLarger = (item) =>
    item.taskId !== run.taskId && item.isSample && item.items.some(asksTheSame);
  const largerRun = resolutionInView ? sameQuestion.runs.find(isLarger) : null;
  const hubSeed = (extra) => ({
    unit,
    filters: splitWindow(summary?.scope?.filters).filters,
    dateOption: summary?.scope?.date_preset || "Custom",
    window: run.window,
    // Each with the answer this page marks, so asked again it is marked too.
    questions: questions.map((item) => ({
      ...item,
      question: item.fullQuestion || item.question,
    })),
    ...(askedTopic
      ? {
          topic: {
            lens: askedTopic.lens,
            topicId: askedTopic.topic_id,
            name: askedTopic.name,
          },
        }
      : {}),
    ...extra,
  });
  const here = `${globalThis.location?.pathname || ""}${globalThis.location?.search || ""}`;
  // The new question's way back names this run, and a toast says what was
  // filled in, as the design does, in the hub's words (an agent's runs):
  // the composer gives it once it has counted the whole population
  // (`sampleNotice`), so the toast can name it.
  const askOnSample = () => {
    const words = hubUnitMeta(unit, unitWord);
    navigate(
      askLink(
        projectId,
        {
          ...hubSeed({ filters: [], topic: undefined }),
          check: "resolution",
          sampleNotice: 1000,
          origin: {
            kind: "ask",
            label: sourceRunLabel(run, words),
            href: here,
          },
        },
        { target: HUB_TARGET },
      ),
    );
  };
  let larger = null;
  if (resolutionInView && largerRun)
    larger = {
      label: "See 1,000 run",
      onClick: () =>
        navigate(
          `${hubPath(projectId, HUB_TABS.ASK)}?run=${largerRun.taskId}&unit=${largerRun.unit}`,
        ),
    };
  else if (resolutionInView)
    larger = { label: "Ask on 1,000", onClick: askOnSample };
  const queryClient = useQueryClient();
  const [deleting, setDeleting] = useState(false);
  // The ⋯'s Delete, once confirmed. The page (onDeleted) drops the run from
  // what it has read and opens the newest; without one, History is read
  // again and the hub's Ask opens.
  const deleteRun = async () => {
    setDeleting(true);
    setActionError(null);
    // Its reads stop before the delete is sent: a summary read landing
    // after it would be answered 404.
    markRunDeleted(run.taskId);
    queryClient.cancelQueries(runQueryFilter(projectId, run.taskId));
    try {
      await deleteAskRun(run.taskId);
      if (onDeleted) {
        onDeleted(run.taskId);
        return;
      }
      queryClient.invalidateQueries({ queryKey: [HISTORY_KEY, projectId] });
      enqueueSnackbar("Run deleted", { variant: "success" });
      navigate(hubAskLink(projectId, unit));
    } catch (error) {
      // Refused: it may have been resumed since the dialog opened. It is read
      // again so the page shows where it stands, and nothing else is tried.
      markRunDeleted(run.taskId, false);
      run.refetch?.();
      setActionError(
        getSafeActionErrorMessage(error, "The run couldn't be deleted."),
      );
    } finally {
      setDeleting(false);
    }
  };

  // While an answer is focused the selection bar is docked at the bottom,
  // after the last rows and never over them. It shows while a selection is
  // counted too.
  const barShown =
    Boolean(filterLabel) && (tableCounting || (tableTotal ?? 1) > 0);
  return (
    <Box
      ref={answerRef}
      sx={{
        px: 3,
        pt: 2.5,
        pb: barShown ? 0 : 4,
        maxWidth: CONTENT_WIDTH,
        mx: "auto",
      }}
    >
      <Stack spacing={2.5}>
        <Box>
          {/* Inside the hub the way back stays in the hub: a new question on
              its Ask tab. On Observe it is the view the rows came from. */}
          <Link
            component={RouterLink}
            to={
              back
                ? back.href
                : inHub
                  ? hubAskLink(projectId, unit)
                  : sourceViewLink(projectId, unit)
            }
            title={
              back
                ? `Back to ${back.label}`
                : inHub
                  ? "Back to a new question"
                  : undefined
            }
            underline="hover"
            color="text.secondary"
            variant="body2"
            sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
          >
            <Iconify icon="solar:arrow-left-linear" width={14} />
            {back ? back.label : inHub ? "Ask" : sourceViewTitle(unit)}
          </Link>
          {/* Somebody opening this run from the list never saw the explanation
              it was asked from: the line says what it is. There, the first
              crumb reads Ask and comes back to this run. */}
          {explanation && (
            <Link
              component={RouterLink}
              to={explanation.href}
              state={{
                from: "ask",
                back: `${runPlace.pathname}${runPlace.search}`,
              }}
              underline="hover"
              color="text.secondary"
              variant="body2"
              sx={{ ml: 1.5 }}
            >
              {askedFromWords(explanation.label)}
            </Link>
          )}
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="flex-start"
            flexWrap="wrap"
            useFlexGap
            sx={{ mt: 1 }}
          >
            <Box
              sx={{
                flex: "1 1 360px",
                minWidth: 0,
                display: "flex",
                alignItems: "flex-start",
                gap: 1.25,
              }}
            >
              <Typography
                variant="m1"
                component="h1"
                title={question?.fullQuestion || undefined}
                sx={{ fontWeight: 600 }}
              >
                {question?.question ||
                  (run.status !== "error" && (
                    <Skeleton variant="text" width={420} />
                  ))}
              </Typography>
              {/* Inside the hub the answer type is a chip beside the
                  question. */}
              {answerTypeChip && (
                <Chip
                  size="small"
                  variant="outlined"
                  label={answerTypeChip}
                  sx={{ flexShrink: 0, mt: 0.25 }}
                />
              )}
            </Box>
            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              flexWrap="wrap"
              useFlexGap
              sx={{ pt: 0.25 }}
            >
              {!creating && run.summary && (
                <RunControls
                  run={run}
                  onControl={control}
                  onCancel={() => setConfirmCancel(true)}
                  busy={acting || !canRun}
                  retryElsewhere={
                    nothingAnswered ||
                    bannerRetries(
                      run,
                      question,
                      focus.configId === question?.configId
                        ? focus.answer
                        : null,
                    )
                  }
                />
              )}
              {onRunAgain && RERUNNABLE_STATES.has(run.status) && (
                <Button
                  size="small"
                  // The way forward from a cancelled or failed run; a
                  // selection's Find patterns takes the primary while it's on.
                  variant={
                    run.status === "done" || filterLabel
                      ? "outlined"
                      : "contained"
                  }
                  color={
                    run.status === "done" || filterLabel ? "inherit" : "primary"
                  }
                  disabled={
                    !canRun ||
                    closing ||
                    !jev.available ||
                    jev.isLoading ||
                    rerunning ||
                    Boolean(runAgainConfirm)
                  }
                  startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                  onClick={() => onRunAgain()}
                >
                  {rerunning
                    ? "Starting…"
                    : needsEvaluator
                      ? "Recreate question"
                      : failedBeforeAnswering
                        ? "Retry"
                        : "Run again"}
                </Button>
              )}
              {/* Without Jev's key a run can't start again: why, beside it,
                  as the composer says it beside Ask. */}
              {onRunAgain &&
                RERUNNABLE_STATES.has(run.status) &&
                !jev.isLoading &&
                !jev.available && (
                  <InfoTip name="Why it can't run again" tip={jev.reason} />
                )}
              {trackShown && (
                <>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    aria-haspopup="menu"
                    aria-expanded={Boolean(trackAnchor)}
                    startIcon={
                      <Iconify
                        icon={
                          trackDone
                            ? "solar:check-circle-linear"
                            : "solar:widget-4-linear"
                        }
                        width={14}
                      />
                    }
                    onClick={(event) => setTrackAnchor(event.currentTarget)}
                  >
                    {trackDone || "Track as topic"}
                  </Button>
                  <Menu
                    anchorEl={trackAnchor}
                    open={Boolean(trackAnchor)}
                    onClose={() => setTrackAnchor(null)}
                    anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                    transformOrigin={{ vertical: "top", horizontal: "right" }}
                  >
                    <TrackAsTopicMenuItems
                      projectId={trackProjectId}
                      run={run}
                      task={trackTask}
                      onDone={() => setTrackAnchor(null)}
                    />
                  </Menu>
                </>
              )}
              {/* In the hub, Keep answering is in the run's ⋯. */}
              {!inHub &&
                (unit === "traces" || unit === "spans") &&
                liveFilters &&
                run.status === "done" && (
                  <KeepAnswering
                    projectId={projectId}
                    run={{ items: questions, scopeFilters: liveFilters }}
                    startedBy={startedBy}
                    navigate={navigate}
                    unit={unit}
                    billed={run.creditsUsed != null}
                    managed={managedMode}
                    disabled={!canRun}
                  />
                )}
              {inHub ? (
                <HubRunMenu
                  questions={questions}
                  larger={larger}
                  explain={explain}
                  keep={
                    liveUnit && liveFilters && run.status === "done"
                      ? {
                          live: answeredLive,
                          stopBlocked: canStopLiveTask(liveTask.data)
                            ? null
                            : STOP_ONCE_STARTED,
                          plural: meta.plural,
                          what: keepWhat,
                          disabled: !canRun || keepBusy || liveTask.isLoading,
                          blocked: keepBlocked,
                          onStart: startKeep,
                          onStop: stopKeep,
                        }
                      : undefined
                  }
                  canEdit={canRun && questions.length > 0}
                  // The run's questions, date and filters: in this page's
                  // composer, or in the hub's Ask.
                  onEditAsNew={() =>
                    onEditAsNew
                      ? onEditAsNew(runQuestions, unit, hubSeed({}))
                      : navigate(
                          askLink(projectId, hubSeed({}), {
                            target: HUB_TARGET,
                          }),
                        )
                  }
                  onOpenEvaluator={(item) =>
                    navigate(`/dashboard/evaluations/${item.templateId}`)
                  }
                  onExport={run.taskId ? () => exportCsv() : undefined}
                  onCopyLink={copyLink}
                  onDelete={run.taskId && canRun ? deleteRun : undefined}
                  deleting={deleting}
                  deleteDisabledReason={
                    canRun && !deletable
                      ? "Pause or stop the run first"
                      : undefined
                  }
                  deleteTitle={canRun ? undefined : VIEWER_CANT_RUN}
                />
              ) : (
                <MoreMenu questions={questions} onCopyLink={copyLink} />
              )}
            </Stack>
          </Stack>
          {!canRun && (
            <Typography
              variant="caption"
              color="text.secondary"
              component="p"
              sx={{ mt: 0.5 }}
            >
              {VIEWER_CANT_RUN}
            </Typography>
          )}
          {inHub ? (
            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              flexWrap="wrap"
              useFlexGap
              sx={{ mt: 0.5 }}
            >
              <Typography
                variant="body2"
                color="text.subtitle"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {metaLine.join(" · ")}
              </Typography>
              {answeredLive && (
                <Tooltip arrow describeChild title={liveTip}>
                  <Box
                    component="span"
                    tabIndex={0}
                    sx={{ display: "inline-flex", cursor: "help" }}
                  >
                    <StatusBadge variant="dot" status="live" />
                  </Box>
                </Tooltip>
              )}
            </Stack>
          ) : (
            <Typography
              variant="body2"
              color="text.subtitle"
              sx={{ mt: 0.5, fontVariantNumeric: "tabular-nums" }}
            >
              {metaLine.join(" · ")}
            </Typography>
          )}
          {questions.length > 1 && (
            <Box sx={{ mt: 1 }}>
              <CustomTabs
                value={
                  questions.some((item) => item.configId === question?.configId)
                    ? question.configId
                    : false
                }
                variant="scrollable"
                scrollButtons="auto"
                allowScrollButtonsMobile
                aria-label="Questions"
              >
                {questions.map((item, index) => (
                  <Tab
                    key={item.configId || index}
                    value={item.configId}
                    // On click, not Tabs' onChange: choosing the question
                    // already shown still clears its filter.
                    onClick={() => {
                      setFocus({ configId: item.configId, answer: null });
                      setSelection(null);
                    }}
                    title={item.fullQuestion || item.question}
                    label={
                      <QuestionTabLabel
                        label={`${index + 1} · ${item.question}`}
                      />
                    }
                  />
                ))}
              </CustomTabs>
            </Box>
          )}
        </Box>

        {answerHeadline.length > 0 &&
          !failedBeforeAnswering &&
          inHub &&
          question &&
          split && (
            <HubAnswerNumbers
              question={question}
              split={split}
              unsure={lowConfidence}
              detail={numbersDetail}
              extra={
                <AgreementChip agreement={agreed} answered={split.answered} />
              }
            />
          )}
        {answerHeadline.length > 0 && !failedBeforeAnswering && !inHub && (
          <Box>
            <Typography variant="h5" component="p" aria-label="Answer summary">
              {answerHeadline.join(" · ")}
            </Typography>
            {countsFor && (
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {countsFor}
              </Typography>
            )}
            {lowConfidence > 0 && (
              <Typography variant="body2" color="text.secondary">
                Low-confidence answers are included in these counts, not extra
                answers. Jev reported confidence below 60%.
              </Typography>
            )}
            {unit === "users" && (
              <Typography variant="body2" color="text.secondary">
                {USERS_VOTE_WORDS}
              </Typography>
            )}
          </Box>
        )}
        {/* Only beside a summary: a run that is gone shows none of its answers.
            In the hub the split card says the same once it has two sides. */}
        {change &&
          summary &&
          question &&
          !failedBeforeAnswering &&
          !splitCardShown && (
            <AskChangeSplit
              projectId={projectId}
              taskId={run.taskId}
              tz={run.tz}
              unit={unit}
              question={question}
              change={change}
              live={live}
            />
          )}
        <StatusLine run={run} unit={unit} creating={creating} />
        {failedBeforeAnswering && (
          <Alert
            severity="error"
            action={questions
              .filter((item) => item.templateId)
              .map((item, index, editable) => (
                <Button
                  key={item.configId}
                  size="small"
                  variant="outlined"
                  color="inherit"
                  component={RouterLink}
                  to={`/dashboard/evaluations/${item.templateId}`}
                >
                  Fix evaluator{editable.length > 1 ? ` ${index + 1}` : ""}
                </Button>
              ))}
          >
            {needsEvaluator
              ? "No answers were saved. The saved evaluator is no longer available. Recreate the question to run it again."
              : "No answers were saved. Check the evaluator or retry the run."}
          </Alert>
        )}
        {nothingAnswered && (
          <Alert
            severity="error"
            sx={ALERT_ACTIONS_WRAP}
            action={
              <Stack
                direction="row"
                spacing={1}
                useFlexGap
                flexWrap="wrap"
                justifyContent="flex-end"
              >
                {failure?.ai_providers && (
                  <Button
                    size="small"
                    color="inherit"
                    component={RouterLink}
                    to={AI_PROVIDERS_SETTINGS_PATH}
                  >
                    Open AI Providers
                  </Button>
                )}
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled={acting || !canRun}
                  startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                  onClick={() => control("retry_failed")}
                >
                  Retry {run.failed.toLocaleString()}{" "}
                  {run.failed === 1 ? "row" : "rows"}
                </Button>
              </Stack>
            }
          >
            {failure?.message
              ? failure.every
                ? failure.message
                : `${failure.message} Some rows failed for another reason; open a row to see why.`
              : "Open a row to see why Jev couldn't answer it."}
          </Alert>
        )}
        {copied && (
          <Alert severity="success" onClose={() => setCopied(false)}>
            Link copied. It opens this run with its answers.
          </Alert>
        )}
        {actionError && (
          <Alert severity="error" onClose={() => setActionError(null)}>
            {actionError}
          </Alert>
        )}
        {confirmCancel && (live || PAUSED_STATES.has(run.status)) && (
          <Alert
            severity="warning"
            action={
              <Stack direction="row" spacing={1}>
                <Button size="small" onClick={() => setConfirmCancel(false)}>
                  Back
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="error"
                  disabled={acting}
                  onClick={async () => {
                    setConfirmCancel(false);
                    await control("cancel");
                  }}
                >
                  Stop run
                </Button>
              </Stack>
            }
          >
            {cancelWords(savedAnswerCount(summary?.counts))}
          </Alert>
        )}
        {confirmMore && (
          <Alert
            severity="warning"
            action={
              <Stack direction="row" spacing={1}>
                <Button size="small" onClick={() => setConfirmMore(null)}>
                  Back
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={acting}
                  onClick={() =>
                    control("read_more", {
                      ...(confirmMore.more ? { more: confirmMore.more } : {}),
                      confirm: true,
                    })
                  }
                >
                  Start
                </Button>
              </Stack>
            }
          >
            {`Read ${upTo}${Number(confirmMore.rows || 0).toLocaleString()} more ${rowNoun}?`}
            {confirmMore.credits != null
              ? ` That is ${creditWords(confirmMore.credits)}.`
              : ""}
          </Alert>
        )}
        {runAgainConfirm && (
          <Alert
            severity="warning"
            action={
              <Stack direction="row" spacing={1}>
                <Button size="small" onClick={onCancelRunAgain}>
                  Back
                </Button>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={rerunning}
                  onClick={() => onRunAgain({ confirm: true })}
                >
                  Start
                </Button>
              </Stack>
            }
          >
            Read {upTo}
            {Number(runAgainConfirm.rows || 0).toLocaleString()} {rowNoun}{" "}
            again?
            {runAgainConfirm.credits != null
              ? ` That is ${creditWords(runAgainConfirm.credits)}.`
              : ""}{" "}
            You can pause or stop it while it runs.
          </Alert>
        )}

        {/* A run without an answer has no sample to estimate from, nor one
            that hasn't picked its rows yet (it has read none of them). */}
        {!failedBeforeAnswering && !nothingAnswered && !summary?.preparing && (
          <SampleBanner
            run={run}
            unit={unit}
            question={question}
            focusAnswer={
              focus.configId === question?.configId ? focus.answer : null
            }
            onControl={control}
            busy={acting || !canRun}
          />
        )}

        {run.status === "error" && isUnavailable(run.error) ? (
          // Deleted (or another organization's), or no longer this person's
          // to read: a retry won't bring it back.
          <Alert severity="error">
            {isNotFound(run.error)
              ? "This run can't be opened. It or its project was deleted, or it belongs to another organization."
              : "This run can't be opened. You don't have access to it."}
          </Alert>
        ) : run.status === "error" ? (
          <Alert
            severity="error"
            action={
              <Button size="small" onClick={run.refetch}>
                Retry
              </Button>
            }
          >
            This run couldn&apos;t be loaded. It may have been deleted, or the
            connection dropped.
          </Alert>
        ) : (
          <>
            {/* Only when the answer's share stepped on a day of the run. */}
            {inHub && !running && (
              <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
                <AskWhyLink
                  projectId={projectId}
                  taskId={run.taskId}
                  question={question}
                  focusAnswer={focusAnswer}
                  summary={summary}
                  runWindow={run.window}
                />
              </Box>
            )}
            {inHub && (
              <SplitCard
                split={versionSplit}
                question={question}
                origin={origin}
                unit={unit}
                runWindow={run.window}
              />
            )}
            <AskChartBoundary name="Timeline" resetKey={summary}>
              <AskTimeline {...chartProps} selection={selection} />
            </AskChartBoundary>
            <AskChartBoundary name="Patterns" resetKey={summary}>
              <AskPatterns
                {...chartProps}
                onShowRows={
                  inHub
                    ? () =>
                        rowsRef.current?.scrollIntoView?.({
                          behavior: window.matchMedia?.(
                            "(prefers-reduced-motion: reduce)",
                          )?.matches
                            ? "auto"
                            : "smooth",
                          block: "start",
                        })
                    : undefined
                }
              />
            </AskChartBoundary>
            {questions.length > 1 && (
              <AskChartBoundary name="Cross-question view" resetKey={summary}>
                <AskCrossTab {...chartProps} />
              </AskChartBoundary>
            )}
            <AskChartBoundary name="Heatmap" resetKey={summary}>
              <AskHeatmap
                {...chartProps}
                // Shaded by the problem answer, else by "No".
                problemAnswer={problem || "No"}
                onReadMore={
                  canRun && run.sample?.can_extend && run.status !== "cancelled"
                    ? () =>
                        control(
                          "read_more",
                          run.sample.next_size > 0
                            ? { more: run.sample.next_size }
                            : {},
                        )
                    : undefined
                }
                readingMore={
                  acting ||
                  (PAUSED_STATES.has(run.status) &&
                    run.pending + run.notRead > 0)
                }
              />
            </AskChartBoundary>
            <AskRowsTable
              sectionRef={inHub ? rowsRef : undefined}
              resetKey={
                inHub
                  ? selection || `${focus.configId}|${focus.answer}`
                  : undefined
              }
              records={tableRows}
              questions={questions}
              unit={unit}
              onOpen={openFromPage}
              filterLabel={filterLabel}
              onClearFilter={clearFilter}
              total={tableTotal}
              runTotal={run.total}
              loading={!selectedRecords && rows.isLoading}
              counting={tableCounting}
              // Rows land while Jev reads: until the run ends, no rows means
              // none read yet, not none matching. A paused or stalled run
              // reads nothing more until it is resumed, so it says so.
              waiting={
                !filterLabel &&
                (Boolean(creating) ||
                  LIVE_STATES.has(run.status) ||
                  PAUSED_STATES.has(run.status) ||
                  run.status === "stalled")
              }
              paused={
                !creating &&
                (run.status === "paused" || run.status === "stalled")
              }
              error={!selectedRecords && rows.isError}
              onRetry={rows.refetch}
              hasMore={!selectedRecords && rows.hasMore}
              loadingMore={rows.isFetchingMore}
              onLoadMore={rows.loadMore}
              onExport={run.taskId ? exportCsv : undefined}
            />
          </>
        )}

        {barShown && (
          <SelectionBar
            // While a hand-off reads the rows the label is a status, not
            // "· <answer>".
            hub={inHub && !handing}
            // Counting, as the rows' header says, until this selection's
            // rows are read: never the last selection's count.
            count={tableCounting ? null : tableTotal}
            unit={unit}
            label={handing ? "Reading the rows…" : barLabel}
            onFindPatterns={findPatterns}
            patternsLocked={insightsDenied}
            gridLink={showSelectionInTraces}
            gridHint={
              tracesByFilter
                ? `Over ${GRID_LINK_MAX.toLocaleString()} traces, Show in Traces filters on this answer: it lists every trace this evaluator answered that way in the window, not only this run's.`
                : undefined
            }
            notice={handoverNotice}
            onClear={clearFilter}
          />
        )}
      </Stack>

      {opened && unit === "sessions" && (
        <Suspense fallback={null}>
          <TracesDrawer
            open
            onClose={closeSession}
            projectId={projectId}
            rowData={{ session_id: opened.id }}
            topic={openedTopicChip}
            walk={sessionWalk}
            page={openedOver}
            notice={
              question && (
                <OpenedAnswer
                  record={
                    // A square holds no reason; its row, where read, does.
                    tableRows.find(isOpened) || opened
                  }
                  question={question}
                />
              )
            }
          />
        </Suspense>
      )}
      {opened && (unit === "traces" || unit === "spans") && (
        // A trace's topic shows in the drawer's header, as a session's does.
        <TraceTopicContext.Provider
          value={unit === "traces" ? openedTopicChip || null : null}
        >
          <TraceDetailDrawerV2
            open
            onClose={() => setOpened(null)}
            projectId={projectId}
            traceId={unit === "spans" ? opened.trace_id : opened.id}
            initialSpanId={unit === "spans" ? opened.id : undefined}
            onPrev={() => stepTo(-1)}
            onNext={() => stepTo(1)}
            hasPrev={openedAt > 0}
            hasNext={openedAt >= 0 && openedAt < walked.length - 1}
          />
        </TraceTopicContext.Provider>
      )}
    </Box>
  );
}

AskRunView.propTypes = {
  projectId: PropTypes.string.isRequired,
  run: PropTypes.object.isRequired,
  unit: PropTypes.oneOf(["traces", "spans", "sessions", "users"]).isRequired,
  scope: PropTypes.shape({
    label: PropTypes.string,
    filters: PropTypes.array,
  }),
  creating: PropTypes.bool,
  // Started on this page: the hub says when it finishes, once.
  launched: PropTypes.bool,
  // Run again; `{confirm: true}` once the person confirmed its credits.
  onRunAgain: PropTypes.func,
  rerunning: PropTypes.bool,
  needsEvaluator: PropTypes.bool,
  // A Run again held back for the person to confirm: {rows, credits}.
  runAgainConfirm: PropTypes.shape({
    rows: PropTypes.number,
    credits: PropTypes.number,
  }),
  onCancelRunAgain: PropTypes.func,
  // The question to open on, by config id (a rail card's in the hub).
  initialQuestion: PropTypes.string,
  // Insights hub only. Open the composer with these questions, over the
  // run's scope: (questions, unit, seed).
  onEditAsNew: PropTypes.func,
  // Insights hub only. The run was deleted: (taskId).
  onDeleted: PropTypes.func,
  // Insights hub only. Keep answering saved, resumed or stopped a live
  // task: (taskId).
  onLiveSaved: PropTypes.func,
  // Asked about a change: what to compare its answers by (askChange.js).
  change: PropTypes.string,
};
