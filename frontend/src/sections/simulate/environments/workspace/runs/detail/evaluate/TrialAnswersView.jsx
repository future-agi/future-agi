import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  LinearProgress,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";

import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip/MetricStrip";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { CustomTabs } from "src/components/tabs/tabs";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { answerColor } from "src/sections/projects/LLMTracing/InstantEval/results/answerColors";
import {
  ERROR_ANSWER,
  SKIPPED_ANSWER,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";

import StatusChip from "../../StatusChip";
import {
  OUTCOME_LABEL,
  answerItemOf,
  askScopeLabelOf,
  creditsLabel,
  denominatorLine,
  elapsedMsOf,
  labelOfMark,
  labelsOfQuestion,
  leftUnreadRow,
  markOfRow,
  outcomeOfCall,
  readsLabelOfKinds,
  scenarioOfCallName,
  statusLineOf,
  tallyOf,
  trialOfCallName,
  whenOf,
  whyOfUnreadRow,
} from "./askModel";
import ResultIdentity from "./ResultIdentity";
import StopAnswerDialog from "./StopAnswerDialog";
import { resultStatusOf, statusDotOf } from "./resultStatus";

/*
  One ask's answers: Observe's Instant eval results, for a run's trials. A tab
  per question; each shows the counts, one square per trial grouped by
  scenario, the answers set beside the run's own task checks, then every
  trial with its answer and why. Picking an answer in the tiles or the legend
  dims the rest and filters the tables; picking it again, or the open
  question's tab, clears it.
*/
const SQUARE = 14;
const ROWS_STEP = 100;
const OUTCOME_ORDER = ["passed", "failed", "unmeasured", "error"];

const SectionHead = ({ title, sub, right }) => (
  <Stack direction="row" alignItems="flex-end" spacing={2} sx={{ mb: 1 }}>
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <Typography sx={{ typography: "m3", fontWeight: 500 }}>
        {title}
      </Typography>
      {sub && (
        <Typography
          component="div"
          sx={{ typography: "s3", color: "text.tertiary" }}
        >
          {sub}
        </Typography>
      )}
    </Box>
    {right}
  </Stack>
);
SectionHead.propTypes = {
  title: PropTypes.node,
  sub: PropTypes.node,
  right: PropTypes.node,
};

const cellSx = { typography: "s1", color: "text.secondary", py: 0, px: 1.5 };
const headSx = {
  typography: "s2",
  fontWeight: 500,
  color: "text.tertiary",
  bgcolor: "transparent",
  height: TABLE_HEADER_HEIGHT.default,
  py: 0,
  px: 1.5,
};

const pctOf = (n, of) => (of ? `${Math.round((n / of) * 100)}%` : "—");

/** A question's trials, one per call, with the run's own record of the call. */
function trialsOf(ask, question, calls) {
  return (ask.results || [])
    .filter((row) => row.question_key === question.key)
    .map((row) => {
      const call = calls.byId.get(row.call_execution_id) || null;
      const mark = markOfRow(row);
      const notRead = mark === SKIPPED_ANSWER || leftUnreadRow(row);
      const cannotOpen =
        row.cause === "calls_gone" ||
        row.cause === "not_found" ||
        (!call &&
          Boolean(calls?.complete) &&
          !calls?.isLoading &&
          !calls?.error);
      return {
        id: row.call_execution_id,
        row,
        call,
        mark,
        notRead,
        cannotOpen,
        scenario: call?.sourceScenario || scenarioOfCallName(row.call_name),
        trial:
          trialOfCallName(row.call_name) ||
          (call?.trialIndex ? `Trial ${call.trialIndex}` : ""),
        outcome: call ? outcomeOfCall(call) : "unmeasured",
        failed: call?.status === "failed",
      };
    });
}

/** Trials grouped by scenario, in the order the scenarios first appear. */
function byScenario(trials) {
  const groups = new Map();
  trials.forEach((one) => {
    if (!groups.has(one.scenario)) groups.set(one.scenario, []);
    groups.get(one.scenario).push(one);
  });
  return [...groups.entries()].map(([name, rows]) => ({
    name,
    rows: [...rows].sort(
      (a, b) => (a.call?.trialIndex ?? 0) - (b.call?.trialIndex ?? 0),
    ),
  }));
}

export default function TrialAnswersView({
  ask,
  runLabel,
  calls,
  canStop = true,
  stopping = false,
  onStop,
  onAskAgain,
  onOpenCall,
}) {
  const theme = useTheme();
  const [qi, setQi] = useState(0);
  const [focus, setFocus] = useState(null);
  const [confirmStop, setConfirmStop] = useState(false);
  const [rowsShown, setRowsShown] = useState(ROWS_STEP);
  const [unreadNotice, setUnreadNotice] = useState(null);
  useEffect(() => {
    setUnreadNotice(null);
  }, [qi, focus]);
  const questions = ask.questions || [];
  const q = questions[Math.min(qi, questions.length - 1)];
  const toggle = (mark) => setFocus((f) => (f === mark ? null : mark));
  const handleOpenTrial = (one) => {
    if (one.cannotOpen) {
      setUnreadNotice(one);
      return;
    }
    setUnreadNotice(null);
    onOpenCall?.(one.id);
  };

  const trials = useMemo(
    () => (q ? trialsOf(ask, q, calls) : []),
    [ask, q, calls],
  );
  const groups = useMemo(() => byScenario(trials), [trials]);
  if (!q) return null;

  const tally = tallyOf(
    q.counts,
    trials.map((one) => one.row),
  );
  const answering = ask.status === "running";
  const status = resultStatusOf(ask, {
    read: tally.done,
    errors: tally.errors,
  });
  const item = answerItemOf(q);
  const colorOf = (mark) => answerColor(item, mark, theme);

  // The answers in the question's order; one the question no longer lists
  // still counts, after them.
  const labels = [
    ...labelsOfQuestion(q),
    ...Object.keys(tally.labels).filter(
      (label) => !labelsOfQuestion(q).includes(label),
    ),
  ];
  const counts = labels.map((label) => ({
    mark: label,
    n: tally.labels[label] || 0,
  }));
  const legend = [
    ...counts,
    ...(tally.errors ? [{ mark: ERROR_ANSWER, n: tally.errors }] : []),
    ...(tally.notRead ? [{ mark: SKIPPED_ANSWER, n: tally.notRead }] : []),
  ];
  const strip = legend.map((c) => ({
    key: c.mark,
    label: labelOfMark(c.mark),
    value: c.n,
    hint:
      c.mark === ERROR_ANSWER
        ? "Judge didn't answer"
        : c.mark === SKIPPED_ANSWER
          ? "No evidence to read"
          : pctOf(c.n, tally.answered),
    onClick: () => toggle(c.mark),
  }));

  // Answers against the run's task checks: both stay; neither rewrites the other.
  // Each trial's outcome comes from the run's calls, so the table waits for them.
  const callsRead = !calls.isLoading && !calls.error;
  const outcomes = callsRead
    ? OUTCOME_ORDER.filter((o) => trials.some((one) => one.outcome === o))
    : [];
  const cross = (mark, o) =>
    trials.filter((one) => one.outcome === o && one.mark === mark).length;

  const rows = focus ? trials.filter((one) => one.mark === focus) : trials;
  const dot = statusDotOf(status);

  return (
    <Box>
      {/* ── header ── */}
      <Stack direction="row" alignItems="flex-start" spacing={2}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "m1", fontWeight: 600 }}>
            {q.name}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
          >
            {runLabel} · {askScopeLabelOf(ask)} · {ask.requested} trials · reads{" "}
            {readsLabelOfKinds(q.kinds).toLowerCase()} ·{" "}
            {q.answer_type === "category"
              ? `${(q.labels || []).length} categories`
              : "Yes / No"}
          </Typography>
        </Box>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:restart-linear" width={13} />}
          onClick={onAskAgain}
          disabled={answering || !onAskAgain}
        >
          Ask again
        </Button>
      </Stack>

      <ResultIdentity ask={ask} runLabel={runLabel} />

      {calls.error && (
        <Alert severity="warning" sx={{ mt: 1.5 }}>
          Couldn&apos;t read this run&apos;s calls, so the task-check outcomes
          and actors aren&apos;t shown. The answers are as read.
        </Alert>
      )}

      {questions.length > 1 && (
        <CustomTabs
          value={Math.min(qi, questions.length - 1)}
          variant="scrollable"
          scrollButtons="auto"
          allowScrollButtonsMobile
          sx={{ mt: 1.5 }}
        >
          {questions.map((one, i) => (
            <Tab
              key={one.key}
              value={i}
              /* On click, not Tabs' onChange: choosing the question already
                 open still clears its answer filter. */
              onClick={() => {
                setQi(i);
                setFocus(null);
                setRowsShown(ROWS_STEP);
              }}
              label={
                <Tooltip title={one.name}>
                  <Box
                    component="span"
                    sx={{
                      maxWidth: 220,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                      display: "block",
                    }}
                  >
                    {i + 1} · {one.name}
                  </Box>
                </Tooltip>
              }
            />
          ))}
        </CustomTabs>
      )}

      {/* ── status ── */}
      <Stack spacing={0.75} sx={{ mt: 2 }}>
        <Stack direction="row" alignItems="center" spacing={1}>
          <StatusBadge
            variant="dot"
            status={dot.status}
            role={dot.role}
            label={statusLineOf(status, tally, elapsedMsOf(ask))}
            data-testid="ask-status"
          />
          {answering && canStop && onStop && (
            <Button
              size="small"
              variant="outlined"
              onClick={() => setConfirmStop(true)}
              disabled={stopping}
              sx={{ color: "text.primary", ml: 1 }}
            >
              Stop
            </Button>
          )}
        </Stack>
        {answering && (
          <LinearProgress
            variant="determinate"
            value={tally.toRead ? (tally.done / tally.toRead) * 100 : 0}
            color="primary"
            aria-label="Answers so far"
            sx={{ height: 4, borderRadius: "4px", bgcolor: "background.muted" }}
          />
        )}
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {[
            ask.asked_by ? `Started by ${ask.asked_by}` : "Started",
            whenOf(ask.created_at),
            creditsLabel(ask.credits_estimate),
          ]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      </Stack>
      <StopAnswerDialog
        open={confirmStop}
        answering={answering}
        stopping={stopping}
        onCancel={() => setConfirmStop(false)}
        onConfirm={async () => {
          await onStop?.();
          setConfirmStop(false);
        }}
      />

      {/* ── counts ── */}
      <Box data-testid="answer-tiles">
        <MetricStrip items={strip} sx={{ mt: 1.5 }} />
      </Box>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>
        {questions.length > 1 ? `Question ${qi + 1}: ` : ""}
        {denominatorLine({
          evaluated: tally.answered,
          requested: tally.requested,
          notRead: tally.notRead,
          errors: tally.errors,
          cancelled: tally.cancelled,
          gone: tally.gone,
        })}
      </Typography>

      {/* ── one square per trial ── */}
      <Box sx={{ mt: 3 }}>
        <SectionHead title="Every trial" sub="Red base = task checks failed" />
        <Stack
          direction="row"
          flexWrap="wrap"
          alignItems="flex-end"
          gap="6px"
          sx={{ pb: 0.75, borderBottom: "1px solid", borderColor: "divider" }}
          data-testid="every-trial"
        >
          {groups.map((g) => (
            <Stack key={g.name} direction="column-reverse" gap="3px">
              {g.rows.map((one) => {
                const label = one.mark ? labelOfMark(one.mark) : null;
                const dim = focus && one.mark !== focus;
                return (
                  <Tooltip
                    key={one.id}
                    title={
                      <>
                        {g.name}
                        <br />
                        {[
                          one.trial,
                          one.call?.persona,
                          label ||
                            (leftUnreadRow(one.row)
                              ? "left unread"
                              : "waiting for an answer"),
                          `task checks ${OUTCOME_LABEL[one.outcome]}`,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </>
                    }
                  >
                    <Box
                      component="button"
                      type="button"
                      aria-disabled={one.cannotOpen || undefined}
                      onClick={() => handleOpenTrial(one)}
                      aria-label={`${g.name}, ${label || "waiting"}`}
                      data-failed={one.failed ? "true" : undefined}
                      sx={{
                        width: SQUARE,
                        height: SQUARE,
                        p: 0,
                        border: 0,
                        // The run's own task checks failed: a red base.
                        borderBottom: one.failed ? "3px solid" : 0,
                        borderColor: "status.danger.solid",
                        borderRadius: "2px",
                        cursor: one.cannotOpen ? "default" : "pointer",
                        bgcolor: one.mark ? colorOf(one.mark) : "action.hover",
                        opacity: dim ? 0.2 : 1,
                        transition: "opacity 120ms",
                        "&:focus-visible": {
                          outline: "2px solid",
                          outlineColor: "border.focus",
                          outlineOffset: 1,
                        },
                      }}
                    />
                  </Tooltip>
                );
              })}
            </Stack>
          ))}
        </Stack>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
          {groups.length} {groups.length === 1 ? "scenario" : "scenarios"} ·
          each column is one scenario&apos;s repeats
        </Typography>
        <Stack
          direction="row"
          flexWrap="wrap"
          columnGap={2}
          rowGap={0.5}
          sx={{ mt: 1.5 }}
          data-testid="answer-legend"
        >
          {legend.map((c) => {
            const selected = focus === c.mark;
            const muted = c.mark === ERROR_ANSWER || c.mark === SKIPPED_ANSWER;
            return (
              <Stack
                key={c.mark}
                direction="row"
                alignItems="center"
                spacing={0.75}
                component="button"
                type="button"
                aria-pressed={selected}
                onClick={() => toggle(c.mark)}
                sx={{
                  border: "1px solid",
                  borderColor: selected ? "text.secondary" : "transparent",
                  borderRadius: "6px",
                  px: 0.75,
                  py: 0.25,
                  bgcolor: selected ? "action.selected" : "transparent",
                  cursor: "pointer",
                  opacity: focus && !selected ? 0.45 : 1,
                  "&:focus-visible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                    outlineOffset: 1,
                  },
                }}
              >
                <Box
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "2px",
                    bgcolor: colorOf(c.mark),
                  }}
                />
                <Typography sx={{ typography: "s1", color: "text.primary" }}>
                  {labelOfMark(c.mark)}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {muted ? c.n : `${pctOf(c.n, tally.answered)} · ${c.n}`}
                </Typography>
              </Stack>
            );
          })}
        </Stack>
      </Box>

      {/* ── against the task checks ── */}
      {outcomes.length > 0 && (
        <Box sx={{ mt: 3 }}>
          <SectionHead title="Against the run's task checks" />
          <Table
            size="small"
            aria-label="Answers against the run's task checks"
            sx={{ maxWidth: 640 }}
          >
            <TableHead>
              <TableRow>
                <TableCell sx={headSx}>Answer</TableCell>
                {outcomes.map((o) => (
                  <TableCell key={o} align="right" sx={headSx}>
                    Task checks {OUTCOME_LABEL[o]}
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {counts
                .filter((c) => !focus || c.mark === focus)
                .map((c) => (
                  <TableRow key={c.mark} sx={{ height: ROW_HEIGHT.default }}>
                    <TableCell
                      sx={{ ...cellSx, color: "text.primary", fontWeight: 500 }}
                    >
                      {c.mark}
                    </TableCell>
                    {outcomes.map((o) => (
                      <TableCell
                        key={o}
                        align="right"
                        sx={{ ...cellSx, fontVariantNumeric: "tabular-nums" }}
                      >
                        {cross(c.mark, o)}
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
            </TableBody>
          </Table>
        </Box>
      )}

      {/* ── the answers ── */}
      <Box sx={{ mt: 3 }}>
        <SectionHead
          title={`Trials ${rows.length}`}
          sub={
            focus ? (
              <>
                Showing {labelOfMark(focus)}
                {" · "}
                <Box
                  component="button"
                  type="button"
                  onClick={() => setFocus(null)}
                  sx={{
                    border: 0,
                    p: 0,
                    bgcolor: "transparent",
                    color: "text.secondary",
                    cursor: "pointer",
                    typography: "s3",
                    textDecoration: "underline",
                  }}
                >
                  Show all
                </Box>
              </>
            ) : (
              "Click a trial to open its conversation and tool calls"
            )
          }
        />
        {unreadNotice && (
          <Alert
            severity="info"
            onClose={() => setUnreadNotice(null)}
            data-testid="not-read-trial-notice"
            sx={{ mb: 1.5 }}
          >
            {(() => {
              const reason = unreadNotice.notRead
                ? unreadNotice.row?.reason ||
                  whyOfUnreadRow(unreadNotice.row) ||
                  "No transcript for this trial."
                : "This call is no longer available to open.";
              const trialLabel = [unreadNotice.scenario, unreadNotice.trial]
                .filter(Boolean)
                .join(" · ");
              return trialLabel ? `${reason} (${trialLabel})` : reason;
            })()}
          </Alert>
        )}
        {!rows.length ? (
          <EmptyState
            variant="no-results"
            icon="solar:magnifer-linear"
            title="No trials match."
            onClearFilters={focus ? () => setFocus(null) : undefined}
          />
        ) : (
          <>
            <Table
              size="small"
              aria-label="Answers per trial"
              sx={{ tableLayout: "fixed" }}
            >
              <TableHead>
                <TableRow>
                  <TableCell sx={{ ...headSx, width: 96 }}>Trial</TableCell>
                  <TableCell sx={{ ...headSx, width: "24%" }}>
                    Scenario
                  </TableCell>
                  <TableCell sx={{ ...headSx, width: "16%" }}>Actor</TableCell>
                  <TableCell sx={{ ...headSx, width: 120 }}>
                    Task checks
                  </TableCell>
                  <TableCell sx={{ ...headSx, width: 150 }}>Answer</TableCell>
                  <TableCell sx={headSx}>Why</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {rows.slice(0, rowsShown).map((one) => {
                  const label = one.mark ? labelOfMark(one.mark) : null;
                  const why =
                    one.row.reason ||
                    (one.notRead ? whyOfUnreadRow(one.row) : "");
                  return (
                    <TableRow
                      key={one.id}
                      hover={!one.cannotOpen}
                      onClick={() => handleOpenTrial(one)}
                      sx={{
                        height: ROW_HEIGHT.default,
                        cursor: one.cannotOpen ? "default" : "pointer",
                      }}
                    >
                      <TableCell sx={cellSx}>
                        <Typography noWrap sx={{ typography: "s1" }}>
                          {one.trial || "—"}
                        </Typography>
                      </TableCell>
                      <TableCell sx={cellSx}>
                        <Typography
                          noWrap
                          sx={{
                            typography: "s1",
                            fontWeight: 500,
                            color: "text.primary",
                          }}
                        >
                          {one.scenario}
                        </Typography>
                      </TableCell>
                      <TableCell sx={cellSx}>
                        <Typography noWrap sx={{ typography: "s1" }}>
                          {one.call?.persona || "—"}
                        </Typography>
                      </TableCell>
                      <TableCell sx={cellSx}>
                        {one.call ? (
                          <StatusChip status={one.call.status} />
                        ) : (
                          "—"
                        )}
                      </TableCell>
                      <TableCell sx={cellSx}>
                        {label ? (
                          <Stack
                            direction="row"
                            alignItems="center"
                            spacing={0.75}
                          >
                            <Box
                              sx={{
                                width: 8,
                                height: 8,
                                borderRadius: "2px",
                                flexShrink: 0,
                                bgcolor: colorOf(one.mark),
                              }}
                            />
                            <Typography noWrap sx={{ typography: "s1" }}>
                              {label}
                            </Typography>
                          </Stack>
                        ) : (
                          <Typography
                            sx={{ typography: "s1", color: "text.disabled" }}
                          >
                            {leftUnreadRow(one.row) ? "Left unread" : "…"}
                          </Typography>
                        )}
                      </TableCell>
                      <TableCell sx={cellSx}>
                        <Tooltip title={why} placement="top-start">
                          <Typography noWrap sx={{ typography: "s1" }}>
                            {why}
                          </Typography>
                        </Tooltip>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
            {rows.length > rowsShown && (
              <Button
                variant="outlined"
                size="small"
                onClick={() => setRowsShown((n) => n + ROWS_STEP)}
                sx={{ mt: 1 }}
              >
                {`Show more (${rows.length - rowsShown} left)`}
              </Button>
            )}
          </>
        )}
      </Box>
    </Box>
  );
}
TrialAnswersView.propTypes = {
  // The ask's detail: summary fields, questions with counts, and results rows.
  ask: PropTypes.object.isRequired,
  runLabel: PropTypes.string.isRequired,
  // useRunCallIndex: the run's calls by id.
  calls: PropTypes.shape({
    byId: PropTypes.instanceOf(Map),
    isLoading: PropTypes.bool,
    error: PropTypes.object,
  }).isRequired,
  canStop: PropTypes.bool,
  stopping: PropTypes.bool,
  onStop: PropTypes.func,
  onAskAgain: PropTypes.func,
  onOpenCall: PropTypes.func,
};
