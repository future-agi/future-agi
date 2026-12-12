import React, { useDeferredValue, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import {
  formatCount,
  formatShare,
  isYesNo,
  problemAnswer,
  questionLabels,
} from "./askAnswers";
import { chartQuestions, runTally } from "./askSummary";
import {
  MIN_CONSISTENT_SESSIONS,
  MIN_ROWS,
  Q_MAX,
  findConsistency,
  findPatterns,
  marginOfError,
} from "./askStats";
import {
  Swatch,
  VizCard,
  quoted,
  sampleText,
  useAnswerColor,
  useRunData,
  useThrottled,
} from "./vizParts";

// Patterns are only worth computing once a few rows are in.
export const MIN_ANSWERED = 12;
// While answers arrive, patterns are recomputed at most this often (the
// charts take every poll).
export const PATTERNS_EVERY_MS = 10000;
// "Show all" lists this many at a time.
const MORE_PAGE = 50;
const ALL = "__all__";

const DIMENSION_ICON = {
  day: "solar:calendar-linear",
  window: "solar:clock-circle-linear",
  weekday: "solar:calendar-date-linear",
  weekpart: "solar:calendar-mark-linear",
  tod: "solar:clock-square-linear",
  user: "solar:user-linear",
  users: "solar:users-group-rounded-linear",
  consistent: "solar:users-group-two-rounded-linear",
  model: "solar:cpu-linear",
  modelsince: "solar:cpu-linear",
  turns: "solar:chat-round-line-linear",
  error: "solar:danger-circle-linear",
  question: "solar:question-circle-linear",
};

const qText = (q) =>
  q < 0.001 ? "q < 0.001" : `q = ${q.toFixed(q < 0.01 ? 3 : 2)}`;

// The group's share against the rest (in the hub, the whole run), on one
// 0–100% track.
function ShareTrack({ rate, restRate, color }) {
  const theme = useTheme();
  return (
    <Box
      aria-hidden
      sx={{
        position: "relative",
        width: 72,
        height: 6,
        borderRadius: 3,
        bgcolor: "action.hover",
        flexShrink: 0,
      }}
    >
      <Box
        sx={{
          position: "absolute",
          inset: 0,
          width: `${rate * 100}%`,
          borderRadius: 3,
          bgcolor: color,
        }}
      />
      <Box
        sx={{
          position: "absolute",
          top: -3,
          bottom: -3,
          left: `calc(${restRate * 100}% - 1px)`,
          width: 2,
          borderRadius: 1,
          bgcolor: theme.palette.text.primary,
          boxShadow: `0 0 0 1.5px ${theme.palette.background.paper}`,
        }}
      />
    </Box>
  );
}

ShareTrack.propTypes = {
  rate: PropTypes.number.isRequired,
  restRate: PropTypes.number.isRequired,
  color: PropTypes.string,
};

/**
 * Whether a group's gap is good or bad news: "worse" when the answer you want
 * less of is more common, "better" when it is less common, and "flat" when
 * the question names no such answer. Another answer's gap mirrors the
 * problem's only when the question has two answers (`labels`); with more,
 * it can rise beside the problem, so it stays "flat".
 */
export function deltaTone(label, delta, problem, labels = []) {
  if (!problem || !delta) return "flat";
  const rises = delta > 0;
  if (label === problem) return rises ? "worse" : "better";
  if (labels.length !== 2 || !labels.includes(label)) return "flat";
  return rises ? "better" : "worse";
}

const TONE = {
  worse: { color: "status.danger.fg", bgcolor: "status.danger.bg" },
  better: { color: "status.success.fg", bgcolor: "status.success.bg" },
  flat: { color: "text.secondary", bgcolor: "action.hover" },
};

// The group's share against the whole run's, in points: "+12", "−8".
function DeltaChip({ pattern, problem, labels }) {
  const delta = pattern.rate - pattern.overallRate;
  const points = Math.round(Math.abs(delta) * 100);
  const text = points ? `${delta > 0 ? "+" : "−"}${points}` : "0";
  const tone = deltaTone(pattern.label, points ? delta : 0, problem, labels);
  return (
    <Tooltip
      arrow
      describeChild
      title={`${text} points vs ${formatShare(pattern.overallRate)} overall${tone === "flat" ? "" : ` (${tone})`}`}
    >
      <Typography
        component="span"
        variant="s1"
        data-delta={tone}
        sx={{
          ...TONE[tone],
          flexShrink: 0,
          minWidth: 36,
          px: 0.5,
          borderRadius: "4px",
          textAlign: "center",
          fontWeight: 500,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {text}
      </Typography>
    </Tooltip>
  );
}

DeltaChip.propTypes = {
  pattern: PropTypes.object.isRequired,
  problem: PropTypes.string,
  labels: PropTypes.arrayOf(PropTypes.string),
};

// "Margin of error ±7 points (12 of 40)": how far a group this size could
// move from the run's share by chance alone.
const marginText = (pattern) => {
  const margin = marginOfError(pattern.n, pattern.overallRate);
  return margin === null
    ? ""
    : `Margin of error ±${Math.round(margin * 100)} points (${formatCount(pattern.k)} of ${formatCount(pattern.n)})`;
};

// One callout: the group's answer in counts against the rest, its share on a
// track, and "Show" for its rows. `dense` rows sit under "Show all". In the
// hub (`hub`) it also has a delta chip, its tooltip gives the margin of
// error, and Show then calls `onShowRows`.
function PatternRow({
  pattern,
  color,
  showSwatch,
  inSample,
  counted,
  onSelect,
  dense,
  hub,
  problem,
  labels,
  onShowRows,
}) {
  const head = `${quoted(pattern.label)} ${pattern.where}`;
  const fontSize = dense ? 12 : 13;
  return (
    <Stack
      component="li"
      direction="row"
      spacing={1.5}
      alignItems="center"
      useFlexGap
      flexWrap={hub ? "wrap" : "nowrap"}
      data-pattern={pattern.key}
      sx={{
        py: dense ? 0.5 : 1,
        "&:not(:last-of-type)": {
          borderBottom: "1px solid",
          borderColor: "divider",
        },
      }}
    >
      <Iconify
        icon={DIMENSION_ICON[pattern.dimension] || "solar:widget-linear"}
        width={dense ? 14 : 16}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Tooltip
        arrow
        placement="top-start"
        describeChild
        title={
          hub
            ? marginText(pattern)
            : `Holds after correcting for ${formatCount(counted)} comparisons (${qText(pattern.q)}). Groups need at least ${MIN_ROWS} answered rows and a gap of 10 points (5 where the share doubles or halves).`
        }
      >
        <Typography
          variant="body2"
          // Focusable in the hub, so the margin of error opens by keyboard.
          tabIndex={hub ? 0 : undefined}
          sx={{
            flex: hub ? "1 1 180px" : 1,
            minWidth: 0,
            overflowWrap: "anywhere",
            fontSize,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {showSwatch && (
            <Swatch
              color={color}
              size={9}
              sx={{ display: "inline-block", mr: 0.75 }}
            />
          )}
          <Box component="span" sx={{ fontWeight: dense ? 500 : 600 }}>
            {head}
          </Box>
          : {formatCount(pattern.k)} of {formatCount(pattern.n)} (
          {formatShare(pattern.rate)}) vs {formatShare(pattern.restRate)}{" "}
          {pattern.restText}
          {inSample}
          {pattern.when && (
            <Box component="span" sx={{ color: "text.secondary" }}>
              , {pattern.when}
            </Box>
          )}
          {pattern.within && (
            <Box component="span" sx={{ color: "text.secondary" }}>
              {" "}
              · part of {quoted(pattern.within.label || pattern.label)}{" "}
              {pattern.within.where}
            </Box>
          )}
        </Typography>
      </Tooltip>
      <ShareTrack
        rate={pattern.rate}
        restRate={hub ? pattern.overallRate : pattern.restRate}
        color={color}
      />
      {hub && <DeltaChip pattern={pattern} problem={problem} labels={labels} />}
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={() => {
          onSelect?.(pattern.select.filter, pattern.select.label);
          if (hub) onShowRows?.();
        }}
        sx={{
          flexShrink: 0,

          py: dense ? 0 : 0.25,
          minWidth: 88,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        Show {formatCount(pattern.select.count)}
      </Button>
    </Stack>
  );
}

PatternRow.propTypes = {
  pattern: PropTypes.object.isRequired,
  color: PropTypes.string,
  showSwatch: PropTypes.bool,
  inSample: PropTypes.string,
  counted: PropTypes.number,
  onSelect: PropTypes.func,
  dense: PropTypes.bool,
  hub: PropTypes.bool,
  problem: PropTypes.string,
  labels: PropTypes.arrayOf(PropTypes.string),
  onShowRows: PropTypes.func,
};

// A user question's users who kept getting an answer: how many had it in
// every session read (and in all but one), against what chance would give.
function ConsistencyRow({ line, color, showSwatch, onSelect, onShowRows }) {
  return (
    <Stack
      component="li"
      direction="row"
      spacing={1.5}
      alignItems="center"
      data-consistency={line.label}
      sx={{
        py: 1,
        "&:not(:last-of-type)": {
          borderBottom: "1px solid",
          borderColor: "divider",
        },
      }}
    >
      <Iconify
        icon={DIMENSION_ICON.consistent}
        width={16}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Tooltip
          arrow
          placement="top-start"
          describeChild
          title={`More users than chance alone would give (${qText(line.q)}). Users with at least ${MIN_CONSISTENT_SESSIONS} sessions answered count; a tier counts when its share is surely above the run's.`}
        >
          <Typography
            variant="body1"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {showSwatch && (
              <Swatch
                color={color}
                size={9}
                sx={{ display: "inline-block", mr: 0.75 }}
              />
            )}
            <Box component="span" sx={{ fontWeight: 600 }}>
              {line.text}
            </Box>
          </Typography>
        </Tooltip>
        <Typography
          variant="caption"
          color="text.secondary"
          component="p"
          sx={{ m: 0, fontVariantNumeric: "tabular-nums" }}
        >
          {line.chance}
        </Typography>
      </Box>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={() => {
          onSelect?.(line.select.filter, line.select.label);
          onShowRows?.();
        }}
        sx={{
          flexShrink: 0,

          py: 0.25,
          minWidth: 88,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        Show {formatCount(line.select.count)}
      </Button>
    </Stack>
  );
}

ConsistencyRow.propTypes = {
  line: PropTypes.object.isRequired,
  color: PropTypes.string,
  showSwatch: PropTypes.bool,
  onSelect: PropTypes.func,
  onShowRows: PropTypes.func,
};

/**
 * What stands out: the groups of rows (a day, a stretch of an afternoon, a
 * weekday, the weekend, a time of day, a user, a model, a turn count, errors,
 * another question's answer) where an answer is clearly more or less common
 * than elsewhere. A Yes/No question looks at "No" (or the answer in focus); a
 * category question with nothing in focus looks at every label at once.
 * Each callout is counts only, and "Show" selects the group. The top five
 * are shown, at most two of a kind; "Show all" lists every one that passed,
 * with the ones that sit inside a stronger callout saying so. A user
 * question first lists the users who kept getting an answer (in every
 * session read, or all but one) when there are clearly more of them than
 * chance would give. While the run is answering, they are recomputed at
 * most every 10 seconds.
 */
export default function AskPatterns({
  summary: given,
  records,
  questions: questionList,
  focus,
  onFocus,
  onSelect,
  running,
  window,
  unit: unitProp,
  onShowRows,
}) {
  const colorOf = useAnswerColor();
  const { inHub } = useInsightsHub();
  const { summary, questions, sample, unit } = useRunData({
    summary: given,
    records,
    questions: questionList,
    window,
    unit: unitProp,
    running,
    defer: true,
  });
  // A new answer in focus is looked at in a background render, so the
  // timeline and legend answer the click at once.
  const shownFocus = useDeferredValue(focus);
  // Recomputed at most every 10 seconds while answers arrive, and at once
  // for a new question or answer in focus.
  const focusKey = `${shownFocus?.configId || ""}|${shownFocus?.answer || ""}`;
  // Until enough rows are answered there are no patterns to recompute, only
  // the count so far: each new count is taken at once, and so is the first
  // count with enough rows, so patterns appear as soon as they can.
  const answeredNow = runTally(
    summary,
    questions.find((item) => item.configId === shownFocus?.configId) ||
      questions[0],
  ).answered;
  const gathering = answeredNow < MIN_ANSWERED ? String(answeredNow) : "enough";
  const counts = useThrottled(
    summary,
    running ? PATTERNS_EVERY_MS : 0,
    `${focusKey}|${gathering}`,
  );
  const result = useMemo(
    () =>
      findPatterns({
        summary: counts,
        questions: chartQuestions(questionList, counts),
        focus: shownFocus,
        unit,
      }),
    [counts, questionList, shownFocus, unit],
  );
  const consistency = useMemo(
    () =>
      unit === "users" && result.question
        ? findConsistency({
            summary: counts,
            question: result.question,
            answer: result.answer,
          })
        : [],
    [counts, result.question, result.answer, unit],
  );
  const [moreShown, setMoreShown] = useState(0);
  const { question, answer, patterns, more } = result;
  if (!question || !questions.length) return null;
  const everyLabel = !answer;
  const tooFew = result.answered < MIN_ANSWERED;
  const inSample = sample.isSample ? " in the sample" : "";
  const problem = inHub ? problemAnswer(question) : null;
  const labels = questionLabels(question);
  const rowProps = (pattern) => ({
    pattern,
    color: colorOf(question, pattern.label),
    showSwatch: everyLabel,
    inSample,
    counted: result.counted,
    onSelect,
    ...(inHub ? { hub: true, problem, labels, onShowRows } : {}),
  });

  // The caption says what the callouts below show; with none to show, it
  // only gives the share, so it never reads as a finding.
  const found = !tooFew && patterns.length > 0;
  const caption = !found ? (
    everyLabel ? (
      <>
        Answers to {quoted(question.question)}
        {result.answered > 0 &&
          ` (${formatCount(result.answered)} answered${inSample})`}
        .
      </>
    ) : (
      <>
        {quoted(answer)} to {quoted(question.question)}
        {result.answered > 0 &&
          `: ${formatShare(result.rate)} of ${formatCount(result.answered)} answered${inSample}`}
        .
      </>
    )
  ) : everyLabel ? (
    <>
      Where any answer to {quoted(question.question)} is clearly more or less
      common than in the rest
      {result.answered > 0 &&
        ` (${formatCount(result.answered)} answered${inSample})`}
      .
    </>
  ) : (
    <>
      Where {quoted(answer)} to {quoted(question.question)} is clearly more or
      less common than in the rest
      {result.answered > 0 &&
        ` (${formatShare(result.rate)} of ${formatCount(result.answered)} answered${inSample})`}
      .
    </>
  );

  // In the hub a quiet result is one line, with its reason in a tooltip:
  // groups that differ but could be chance, or no group that differs.
  const groupsText = (count) =>
    `${formatCount(count)} group${count === 1 ? "" : "s"}`;
  const quietLine = (text, tip) => (
    <Tooltip arrow placement="top-start" describeChild title={tip}>
      <Typography
        variant="s1"
        component="p"
        color="text.secondary"
        data-quiet
        sx={{ m: 0, mt: patterns.length ? 0.75 : 0 }}
      >
        {text}
      </Typography>
    </Tooltip>
  );
  const unclearLine =
    inHub && !tooFew && result.unclear > 0
      ? quietLine(
          `+${groupsText(result.unclear)}: too few to tell`,
          "These differ, but the gap could be chance. A larger run would tell.",
        )
      : null;

  let body;
  if (tooFew)
    body = (
      <Typography variant="body1" color="text.secondary">
        {running
          ? `Patterns appear once ${MIN_ANSWERED} rows are answered (${formatCount(result.answered)} so far).`
          : `Too few answers to compare groups (${formatCount(result.answered)}).`}
      </Typography>
    );
  else if (!patterns.length && inHub)
    body =
      unclearLine ||
      quietLine(
        result.groupsChecked
          ? `${groupsText(result.groupsChecked)}: no big difference${running ? " yet" : ""}`
          : "No groups to compare",
        `No day, time, user, model, turn count, error or other answer has a clearly different share of ${everyLabel ? "any answer" : quoted(answer)}.`,
      );
  else if (!patterns.length)
    body = (
      <Typography variant="body1" color="text.secondary">
        {consistency.length ? "Nothing else stands out" : "Nothing stands out"}
        {running ? " yet" : ""}: no day, time, user, model, turn count, error or
        other answer has a clearly different share of{" "}
        {everyLabel ? "any answer" : quoted(answer)} after checking{" "}
        {formatCount(result.tested)} groups.
      </Typography>
    );
  else
    body = (
      <>
        <Box
          component="ol"
          aria-label="Strongest patterns"
          sx={{ m: 0, p: 0, listStyle: "none" }}
        >
          {patterns.map((pattern) => (
            <PatternRow key={pattern.key} {...rowProps(pattern)} />
          ))}
        </Box>
        {more.length > 0 && (
          <Box sx={{ mt: 0.5 }}>
            {moreShown > 0 && (
              <Box
                component="ol"
                aria-label="More patterns"
                start={patterns.length + 1}
                sx={{
                  m: 0,
                  mt: 0.5,
                  p: 0,
                  pl: 1.5,
                  listStyle: "none",
                  borderLeft: "2px solid",
                  borderColor: "divider",
                }}
              >
                {more.slice(0, moreShown).map((pattern) => (
                  <PatternRow key={pattern.key} dense {...rowProps(pattern)} />
                ))}
              </Box>
            )}
            <Stack direction="row" spacing={1} sx={{ mt: 0.5 }}>
              {moreShown < more.length && (
                <Button
                  size="small"
                  color="inherit"
                  aria-expanded={moreShown > 0}
                  onClick={() => setMoreShown((shown) => shown + MORE_PAGE)}
                  startIcon={
                    <Iconify icon="solar:alt-arrow-down-linear" width={16} />
                  }
                  sx={{ color: "text.secondary" }}
                >
                  {moreShown === 0
                    ? `Show all ${formatCount(patterns.length + more.length)}`
                    : `Show ${formatCount(Math.min(MORE_PAGE, more.length - moreShown))} more`}
                </Button>
              )}
              {moreShown > 0 && (
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => setMoreShown(0)}
                  startIcon={
                    <Iconify icon="solar:alt-arrow-up-linear" width={16} />
                  }
                  sx={{ color: "text.secondary" }}
                >
                  Top {formatCount(patterns.length)} only
                </Button>
              )}
            </Stack>
          </Box>
        )}
        {unclearLine}
      </>
    );

  return (
    <VizCard
      title="What stands out"
      label="Patterns"
      caption={inHub ? null : caption}
      info={inHub ? caption : undefined}
      action={
        isYesNo(question) ? (
          <Stack
            direction="row"
            spacing={0.5}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            {inHub && result.answered > 0 && Number.isFinite(result.rate) && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ pr: 1, fontVariantNumeric: "tabular-nums" }}
              >
                All {formatShare(result.rate)}
              </Typography>
            )}
            {question.labels.map((label) => {
              const active = label === answer;
              return (
                <Button
                  key={label}
                  size="small"
                  color="inherit"
                  aria-pressed={active}
                  onClick={() =>
                    onFocus?.({ configId: question.configId, answer: label })
                  }
                  sx={{
                    py: 0.25,
                    minWidth: 0,
                    px: 1,
                    border: "1px solid",
                    // Pressed is neutral, as on the timeline legend: purple
                    // is for the main action and focus.
                    borderColor: active ? "text.secondary" : "divider",
                    bgcolor: active ? "action.selected" : "transparent",
                    color: active ? "text.primary" : "text.secondary",
                    "&:hover": {
                      bgcolor: active ? "action.selected" : "action.hover",
                    },
                  }}
                >
                  {label}
                </Button>
              );
            })}
          </Stack>
        ) : (
          <TextField
            select
            size="small"
            label="Answer"
            value={answer || ALL}
            onChange={(event) =>
              onFocus?.({
                configId: question.configId,
                answer: event.target.value === ALL ? null : event.target.value,
              })
            }
            sx={{ width: 220, maxWidth: "100%" }}
          >
            <MenuItem value={ALL}>All answers</MenuItem>
            {question.labels.map((label) => (
              <MenuItem key={label} value={label}>
                <Swatch
                  color={colorOf(question, label)}
                  size={9}
                  sx={{ mr: 1 }}
                />
                {label}
              </MenuItem>
            ))}
          </TextField>
        )
      }
    >
      {!tooFew && consistency.length > 0 && (
        <Box
          component="ul"
          aria-label="Users who kept getting an answer"
          sx={{
            m: 0,
            mb: 0.5,
            p: 0,
            listStyle: "none",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          {consistency.map((line) => (
            <ConsistencyRow
              key={line.key}
              line={line}
              color={colorOf(question, line.label)}
              showSwatch={everyLabel}
              onSelect={onSelect}
              onShowRows={inHub ? onShowRows : undefined}
            />
          ))}
        </Box>
      )}
      {body}
      {!tooFew && patterns.length > 0 && (
        <Typography
          variant="caption"
          color="text.disabled"
          component="p"
          sx={{ m: 0, mt: 0.75 }}
        >
          Each holds after correcting for {formatCount(result.counted)}{" "}
          comparisons: {formatCount(result.tested)} checked
          {everyLabel ? ` across ${question.labels.length} answers` : ""}, less
          the ones too small to ever stand out (Fisher&apos;s exact test, q &lt;{" "}
          {Q_MAX}).
          {sample.isSample ? ` ${sampleText(sample, unit)}` : ""}
          {running ? " Rechecked every 10 seconds while answers arrive." : ""}
        </Typography>
      )}
    </VizCard>
  );
}

AskPatterns.propTypes = {
  summary: PropTypes.object,
  records: PropTypes.array,
  questions: PropTypes.array,
  focus: PropTypes.shape({
    configId: PropTypes.string,
    answer: PropTypes.string,
  }),
  onFocus: PropTypes.func,
  onSelect: PropTypes.func,
  onOpen: PropTypes.func,
  running: PropTypes.bool,
  unit: PropTypes.oneOf(["traces", "spans", "sessions", "users"]),
  window: PropTypes.array,
  // In the hub, after Show selects a group's rows: bring the table into view.
  onShowRows: PropTypes.func,
};
