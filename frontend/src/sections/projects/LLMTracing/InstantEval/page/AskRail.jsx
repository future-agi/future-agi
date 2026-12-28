import ChangeTemplate from "src/sections/insights-hub/ChangeTemplate";
import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  InputAdornment,
  Link,
  Skeleton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { unitWord } from "src/sections/projects/observePopulation";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { hasPassRule } from "src/sections/topics/explore/track/problemAnswer";
import { isLiveRun, useInstantEvalHistory } from "../useInstantEval";
import { formatAgo } from "../instantEvalUnits";
import AskLiveGroup from "./AskLiveGroup";
import { SplitBar } from "./AskSplitBar";
import { dayGroup, hintWhenCut, hubCardMeta } from "./askFormat";
import { sourceViewTitle } from "./askLinks";
import { displayQuestions, isNotFound } from "./useAskRun";
import { savedAnswerCount, topAnswer } from "./askFilter";
import { withUnwanted } from "./viz/askAnswers";

const ASK_RAIL_WIDTH = 320;
const SEARCH_DEBOUNCE_MS = 250;
// What the rail shows with nothing asked yet, as the `empty` preview.
const NO_HISTORY = { runs: [], isLoading: false, isError: false };
// The rail's own loading and error states, as the ?state= previews show.
const PREVIEW_HISTORY = {
  empty: NO_HISTORY,
  loading: { runs: [], isLoading: true, isError: false },
  error: { runs: [], isLoading: false, isError: true, error: null },
};

// The open run's page states that are still being answered.
const PAGE_LIVE = new Set(["running", "preparing", "pausing"]);
// Runs that ended, or wait, with rows still unanswered: their cards say how
// many were answered, never the size asked for alone.
const UNFINISHED = new Set(["stalled", "paused", "cancelled"]);
// The server calls a run stalled after this long without progress once no
// workflow drains it. History asks no workflow, so a live run quiet for
// longer only says it hasn't moved; its page says where it stands.
const QUIET_AFTER_MS = 90_000;
const NOW_TICK_MS = 15_000;

/**
 * Where a run stands on its card: "live" (being answered), "stalled"
 * (interrupted before finishing), "paused", "cancelled" (stopped by
 * somebody), "quiet" (live, but nothing has moved for longer than the stall
 * bound) or null. The open run's from its page.
 */
function cardState(listed, progress, now) {
  const page = progress?.status;
  if (page && page !== "loading" && page !== "error") {
    if (PAGE_LIVE.has(page)) return "live";
    return UNFINISHED.has(page) ? page : null;
  }
  if (UNFINISHED.has(listed.status)) return listed.status;
  if (!isLiveRun(listed)) return null;
  const moved = Date.parse(listed.lastActivityAt || "");
  return Number.isFinite(moved) && now - moved > QUIET_AFTER_MS
    ? "quiet"
    : "live";
}

// Each card state through the one status map: a live run pulses, one the
// system interrupted (it can resume) is a warning, a quiet one is neutral.
// "Interrupted", not "Stopped": Stop is the user's own action.
const STATE_MARKS = {
  live: { status: "running", label: "Running", title: "Still being answered" },
  stalled: {
    status: "stalled",
    role: "warning",
    label: "Interrupted",
    title: "Interrupted before finishing",
  },
  paused: { status: "paused", label: "Paused", title: "Paused, not finished" },
  cancelled: {
    status: "cancelled",
    label: "Stopped",
    title: "Stopped before finishing",
  },
  quiet: {
    status: "idle",
    role: "neutral",
    label: "No progress lately",
    title: "No progress lately",
  },
};

// Now, moved on while a run is live: a run that stops moving turns quiet on
// its card even when History's polls bring nothing new.
function useNow(ticking) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!ticking) return undefined;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), NOW_TICK_MS);
    return () => clearInterval(timer);
  }, [ticking]);
  return now;
}

// A run that a topic's Create eval started, not somebody asking here.
const isTopicEval = ({ items }) =>
  items.length === 1 &&
  Boolean(items[0].forTopic || hasPassRule(items[0].question));

// One past run: its question, view, size, split and age.
function RunCard({
  runItem: listed,
  selected,
  onOpen,
  onRecreate,
  progress,
  now,
  itemIndex = null,
}) {
  // The open run counts from the summary its page reads, so the card and
  // the page never show two counts while answers land.
  const { inHub } = useInsightsHub();
  const runItem = progress
    ? {
        ...listed,
        answered: progress.settled,
        rows: progress.total || listed.rows,
        counts: progress.counts || listed.counts,
      }
    : listed;
  // The answer the run's origin names as the one you want less of, for its
  // first question, which History doesn't list. Its page says it, and the
  // card keeps it once another run is opened.
  const problem = useRef(null);
  if (progress) problem.current = itemIndex ? null : progress.problem;
  // Inside the hub each question of a run has its own card (`itemIndex`).
  const perQuestion = itemIndex != null;
  const saved = runItem.items[itemIndex ?? 0];
  const item =
    inHub && problem.current ? withUnwanted(saved, problem.current) : saved;
  // As the run's header shows them: without the run's name in front.
  const fullQuestion = displayQuestions(
    runItem.items.map((entry) => entry.question),
  )[itemIndex ?? 0];
  // A topic's eval goes by its short name: its question is a whole prompt.
  const question = (isTopicEval(runItem) && item.name) || fullQuestion;
  const state = cardState(listed, progress, now);
  const mark = STATE_MARKS[state];
  const failed = runItem.status === "failed";
  const answersSaved = savedAnswerCount(runItem.counts);
  const failedBeforeAnswering = failed && !answersSaved;
  const editable = runItem.items.filter((entry) => entry.templateId);
  // A user question counts users, each once; it also says how many of
  // their sessions it read.
  const rows = runItem.rows;
  const sessions =
    runItem.unit === "users" && runItem.sessions != null
      ? `${runItem.sessions.toLocaleString()} sessions read`
      : null;
  // With several questions a row counts once each has its answer, as the
  // run's page says it ("6 of 49 sessions done with both questions"), not
  // as the first question's answers on the bar below.
  const asked = runItem.items.length;
  const progressWords =
    rows == null
      ? ""
      : `${Math.min(runItem.answered, rows).toLocaleString()} of ${rows.toLocaleString()} ${
          asked > 2
            ? `done with all ${asked}`
            : asked === 2
              ? "done with both"
              : "answered"
        }`;
  // The state itself is the badge in front; the line says how far it got.
  const size =
    rows == null
      ? ""
      : state
        ? progressWords
        : [`${rows.toLocaleString()} ${unitWord(runItem.unit, rows)}`, sessions]
            .filter(Boolean)
            .join(" · ");
  const meta =
    inHub && !state
      ? hubCardMeta(runItem, now)
      : [sourceViewTitle(runItem.unit), size, formatAgo(runItem.createdAt)]
          .filter(Boolean)
          .join(" · ");
  // A sample's card says what it was drawn from on hover.
  const metaTitle =
    inHub && runItem.isSample && runItem.population != null
      ? `A random ${(runItem.rows || 0).toLocaleString()} of ${runItem.population.toLocaleString()} ${unitWord(runItem.unit, runItem.population)}`
      : meta;
  // The answers bar: once answers exist, and on an unfinished run before its
  // first answer too, all grey (every row still to come).
  const barCounts =
    item &&
    (runItem.counts?.[item.configId] || (state && rows > 0 ? {} : null));
  const open = () =>
    onOpen(runItem, perQuestion && itemIndex > 0 ? item.configId : undefined);
  return (
    <Box
      role="link"
      tabIndex={0}
      aria-current={selected ? "page" : undefined}
      aria-label={`Open the run: ${question}`}
      onClick={open}
      onKeyDown={(event) => {
        if (event.key === "Enter" && event.target === event.currentTarget)
          open();
      }}
      sx={{
        p: 1.5,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: selected ? "border.selected" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        ...(inHub && {
          borderColor: selected ? "border.selected" : "transparent",
          borderBottomColor: selected ? "border.selected" : "divider",
          bgcolor: selected ? "background.paper" : "transparent",
          outline: selected ? "1px solid" : undefined,
          outlineOffset: -2,
          outlineColor: "border.selected",
          display: "flex",
          flexDirection: "column",
          gap: 0.5,
        }),
        cursor: "pointer",
        transition: "border-color 120ms",
        "&:hover": selected ? undefined : { borderColor: "border.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 2,
        },
      }}
    >
      <Typography
        variant="subtitle2"
        // What the card doesn't show: the other questions, or the one asked
        // where its short name stands.
        {...(perQuestion || (asked === 1 && question === fullQuestion)
          ? hintWhenCut(item?.question || "")
          : { title: runItem.items.map((entry) => entry.question).join("\n") })}
        sx={{
          display: "-webkit-box",
          WebkitLineClamp: 2,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
          minWidth: 0,
        }}
      >
        {question}
      </Typography>
      {runItem.items.length > 1 && !perQuestion && (
        <Typography variant="caption" color="text.secondary" component="p">
          +{runItem.items.length - 1} more question
          {runItem.items.length > 2 ? "s" : ""}
        </Typography>
      )}
      <Stack
        direction="row"
        spacing={0.75}
        alignItems="center"
        sx={{ mt: 0.25, minWidth: 0, order: inHub ? -1 : undefined }}
      >
        {mark && (
          <StatusBadge
            status={mark.status}
            role={mark.role}
            label={mark.label}
            variant="dot"
            title={mark.title}
            sx={{ flexShrink: 0 }}
          />
        )}
        <Typography
          variant="caption"
          color="text.secondary"
          noWrap
          component="p"
          title={metaTitle}
          sx={{ minWidth: 0, fontVariantNumeric: "tabular-nums" }}
        >
          {meta}
        </Typography>
      </Stack>
      {failed && (
        <Stack spacing={0.5} sx={{ mt: 1 }}>
          <StatusBadge
            status="failed"
            label={
              failedBeforeAnswering
                ? "Failed before answering"
                : `Failed · ${answersSaved.toLocaleString()} ${answersSaved === 1 ? "answer" : "answers"} saved`
            }
            size="sm"
            sx={{ alignSelf: "flex-start" }}
          />
          <Typography variant="caption" color="text.secondary">
            {failedBeforeAnswering
              ? "No answers were saved. Check the evaluator or recreate the question."
              : "The run stopped before finishing. Its saved answers are still available."}
          </Typography>
          {editable.map((entry, index) => (
            <Button
              key={entry.configId}
              size="small"
              variant="outlined"
              component={RouterLink}
              to={`/dashboard/evaluations/${entry.templateId}`}
              onClick={(event) => event.stopPropagation()}
              sx={{ alignSelf: "flex-start" }}
            >
              Fix evaluator{editable.length > 1 ? ` ${index + 1}` : ""}
            </Button>
          ))}
          {editable.length < runItem.items.length && onRecreate && (
            <Button
              size="small"
              variant="outlined"
              onClick={(event) => {
                event.stopPropagation();
                onRecreate(runItem);
              }}
              sx={{ alignSelf: "flex-start" }}
            >
              Recreate question
            </Button>
          )}
        </Stack>
      )}
      {barCounts && (
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 1 }}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <SplitBar
              item={item}
              counts={barCounts}
              hub={inHub}
              // Until it finishes (answering, quiet or interrupted), the rows
              // still to come stay grey.
              rows={state ? rows : null}
            />
          </Box>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
          >
            {topAnswer(item, barCounts, inHub)}
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

RunCard.propTypes = {
  runItem: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onRecreate: PropTypes.func,
  // The open run's own counts, state and the bad answer its origin names:
  // {settled, total, counts, status, problem}.
  progress: PropTypes.object,
  now: PropTypes.number.isRequired,
  // Inside the hub: which of the run's questions this card shows.
  itemIndex: PropTypes.number,
};

/**
 * Past Instant eval runs of the project beside the open one, newest first and
 * grouped by day, with search and a collapse toggle.
 */
export default function AskRail({
  projectId,
  configsById,
  selectedId,
  selectedQuestion,
  collapsed,
  onToggle,
  onNew,
  onOpen,
  onRecreate,
  openProgress,
  empty = false,
  preview = null,
}) {
  const { inHub } = useInsightsHub();
  // A ?state= preview shows the rail's own state instead of its history.
  const previewed = PREVIEW_HISTORY[empty ? "empty" : preview] || null;
  const [search, setSearch] = useState("");
  // The hub's rail is titled Questions, and its toggle says so.
  const showLabel = inHub ? "Show questions" : "Show past questions";
  const hideLabel = inHub ? "Hide questions" : "Hide past questions";
  const [query, setQuery] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [search]);
  const fetched = useInstantEvalHistory(projectId, configsById, {
    enabled: !collapsed && !previewed,
    search: query,
  });
  const history = previewed || fetched;
  const now = useNow(history.runs.some(isLiveRun));
  // In the hub the runs that topics' evals started share one folded group
  // after the questions people asked. A search shows what it finds in place.
  const topicEvals = useMemo(
    () => (inHub && !query ? history.runs.filter(isTopicEval) : []),
    [inHub, query, history.runs],
  );
  // Folded until pressed, or while the open run is one of them.
  const [unfolded, setUnfolded] = useState(null);
  const topicEvalsOpen =
    unfolded ?? topicEvals.some((runItem) => runItem.taskId === selectedId);
  const groups = useMemo(() => {
    const out = [];
    history.runs.forEach((runItem) => {
      if (topicEvals.includes(runItem)) return;
      const name = dayGroup(runItem.createdAt);
      const last = out[out.length - 1];
      if (last?.name === name) last.runs.push(runItem);
      else out.push({ name, runs: [runItem] });
    });
    return out;
  }, [history.runs, topicEvals]);
  // Inside the hub the questions answered live sit under "Always on", after
  // Today's runs and before older ones; first while none are listed.
  const listed = !history.isLoading && !history.isError && groups.length > 0;
  const liveAt = listed && groups[0].name === "Today" ? 1 : 0;
  // The runs of a group; inside the hub each question asked in one pass has
  // its own card, opening the same run on that question.
  const renderRuns = (runs) => (
    <Stack spacing={1}>
      {runs.flatMap((runItem) => {
        const progress =
          runItem.taskId === selectedId && openProgress?.taskId === selectedId
            ? openProgress
            : null;
        const indexes =
          inHub && runItem.items.length > 1
            ? runItem.items.map((_, index) => index)
            : [null];
        return indexes.map((index) => {
          const configId = runItem.items[index ?? 0]?.configId;
          const onQuestion =
            index == null ||
            (selectedQuestion ? configId === selectedQuestion : index === 0);
          return (
            <RunCard
              key={`${runItem.taskId}-${index ?? "run"}`}
              runItem={runItem}
              itemIndex={index}
              selected={runItem.taskId === selectedId && onQuestion}
              onOpen={onOpen}
              onRecreate={onRecreate}
              now={now}
              progress={progress}
            />
          );
        });
      })}
    </Stack>
  );
  // One day's runs under its heading.
  const renderGroup = (group) => (
    <Box key={group.name}>
      <Typography
        variant="s3"
        color="text.secondary"
        component="h2"
        fontWeight="fontWeightMedium"
        sx={{
          display: "block",
          mb: 0.75,
          ...(inHub && { letterSpacing: "0.02em" }),
        }}
      >
        {group.name}
      </Typography>
      {renderRuns(group.runs)}
    </Box>
  );
  const topicEvalsGroup = topicEvals.length > 0 && (
    <Box>
      <Button
        size="small"
        color="inherit"
        aria-expanded={topicEvalsOpen}
        onClick={() => setUnfolded(!topicEvalsOpen)}
        startIcon={
          <Iconify
            icon={
              topicEvalsOpen
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={14}
          />
        }
        sx={{ color: "text.secondary", ml: -0.5, mb: 0.75 }}
      >
        Topic evals · {topicEvals.length}
        {history.hasMore && "+"}
      </Button>
      {topicEvalsOpen && renderRuns(topicEvals)}
    </Box>
  );

  if (collapsed)
    return (
      <Stack
        component="nav"
        aria-label="Past questions"
        alignItems="center"
        spacing={1}
        sx={{
          width: 48,
          flexShrink: 0,
          py: 1.5,
          borderRight: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
        }}
      >
        <Tooltip title={showLabel} placement="right" arrow>
          <IconButton size="small" aria-label={showLabel} onClick={onToggle}>
            <Iconify icon="solar:double-alt-arrow-right-linear" width={16} />
          </IconButton>
        </Tooltip>
        <Tooltip title="New question" placement="right" arrow>
          <IconButton size="small" aria-label="New question" onClick={onNew}>
            <Iconify icon="solar:add-linear" width={16} />
          </IconButton>
        </Tooltip>
      </Stack>
    );

  return (
    <Box
      component="nav"
      aria-label="Past questions"
      sx={{
        width: ASK_RAIL_WIDTH,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        borderRight: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Box sx={{ px: 2, pt: 2, pb: 1.5 }}>
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Typography
            variant="m3"
            component={inHub ? "h2" : "h1"}
            title={inHub ? "Saved as Instant evals" : undefined}
            fontWeight={600}
            sx={{ flex: 1 }}
          >
            {inHub ? "Questions" : "Instant eval"}
          </Typography>
          {/* Filled in the hub beside an open run, as the design draws it
              (the design system's filled button). Beside the composer, the
              welcome and on Observe it is outlined, since the view beside
              the rail holds the one primary action. */}
          {inHub && selectedId ? (
            <Button
              size="small"
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={onNew}
            >
              New question
            </Button>
          ) : (
            <Button
              size="small"
              variant="outlined"
              color="primary"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={onNew}
            >
              New question
            </Button>
          )}
          <Tooltip title={hideLabel} arrow>
            <IconButton
              size="small"
              aria-label={hideLabel}
              onClick={onToggle}
              sx={{ color: "text.secondary" }}
            >
              <Iconify icon="solar:double-alt-arrow-left-linear" width={16} />
            </IconButton>
          </Tooltip>
        </Stack>
        <TextField
          size="small"
          fullWidth
          placeholder="Search questions"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          inputProps={{ "aria-label": "Search past questions" }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifer-linear"
                  width={16}
                  sx={{ color: "text.disabled" }}
                />
              </InputAdornment>
            ),
          }}
          sx={{ mt: 1.5, bgcolor: "background.paper" }}
        />
      </Box>

      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2, pb: 2 }}>
        {/* The live group keeps one place in this Stack whatever History
            shows, so it never remounts (losing its page) as History loads. */}
        <Stack spacing={2}>
          {groups.slice(0, liveAt).map(renderGroup)}
          {/* Live questions: in the Insights hub only. */}
          {inHub && !empty && (
            <AskLiveGroup projectId={projectId} query={query} />
          )}
          {history.isLoading ? (
            <Stack spacing={1}>
              {[0, 1, 2, 3].map((key) => (
                <Skeleton key={key} variant="rounded" height={88} />
              ))}
            </Stack>
          ) : history.isError && isNotFound(history.error) ? (
            // The run's page says why; a retry won't bring the project back.
            <Typography variant="body2" color="text.secondary">
              No past questions to show.
            </Typography>
          ) : history.isError ? (
            <Typography variant="body2" color="status.danger.fg">
              Past questions couldn&apos;t be loaded.{" "}
              <Link
                component="button"
                type="button"
                onClick={() => history.refetch()}
              >
                Retry
              </Link>
            </Typography>
          ) : groups.length || topicEvals.length ? (
            <>
              {groups.slice(liveAt).map(renderGroup)}
              {topicEvalsGroup}
              {history.hasMore && (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => history.loadMore()}
                  disabled={history.isFetchingMore}
                  sx={{ alignSelf: "flex-start" }}
                >
                  {history.isFetchingMore ? "Loading…" : "Show older questions"}
                </Button>
              )}
            </>
          ) : (
            <EmptyState
              variant="no-results"
              icon={query ? "solar:magnifer-linear" : "solar:history-linear"}
              title={
                query ? `No questions match “${query}”` : "No questions yet"
              }
              description={
                query
                  ? undefined
                  : "Questions you ask are kept here with their answers."
              }
              // It clears a search, not a filter.
              action={
                query ? (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => setSearch("")}
                  >
                    Clear search
                  </Button>
                ) : undefined
              }
              sx={{ px: 0 }}
            />
          )}
        </Stack>
        {inHub && !query && (
          <Box sx={{ mt: 2 }}>
            <ChangeTemplate heading="Start from a template" />
          </Box>
        )}
      </Box>
    </Box>
  );
}

AskRail.propTypes = {
  projectId: PropTypes.string.isRequired,
  configsById: PropTypes.object.isRequired,
  selectedId: PropTypes.string,
  // Inside the hub: the open run's question in focus, whose card is ringed.
  selectedQuestion: PropTypes.string,
  collapsed: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  onNew: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  onRecreate: PropTypes.func,
  // The open run's counts, state and the bad answer its origin names, from
  // its page: {taskId, settled, total, counts, status, problem}.
  openProgress: PropTypes.object,
  // Shows the rail with nothing asked yet (the ?state=empty preview).
  empty: PropTypes.bool,
  // The ?state=loading or ?state=error preview: the rail's own state.
  preview: PropTypes.oneOf(["loading", "error", null]),
};
