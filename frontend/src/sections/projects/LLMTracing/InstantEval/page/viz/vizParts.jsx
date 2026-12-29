import React, {
  useDeferredValue,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Tooltip, Typography } from "@mui/material";
import {
  alpha,
  darken,
  getContrastRatio,
  lighten,
  useTheme,
} from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { dsPalette } from "src/theme/ds-tokens";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { UNITS } from "src/sections/projects/observePopulation";
import { answerColor, problemAnswerColor } from "../../results/answerColors";
import { shownOn } from "./chartInk";
import { formatCount, formatShares, isYesNo } from "./askAnswers";
import {
  SQUARES_MAX,
  chartQuestions,
  runTally,
  sampleOf,
  summarizeRecords,
} from "./askSummary";

// Pieces the charts share: the run's counts, the card they sit in, its
// header, and the colour of an answer.

/**
 * What every chart reads: the server's summary, or one built from the rows
 * when the page only has rows; the questions; whether it was a sample; and
 * whether there are few enough rows to draw one square each. With `defer`,
 * a new summary (the next poll) is taken up in a background render, so the
 * heavier charts never hold up the page.
 */
export function useRunData({
  summary: given,
  records,
  questions,
  window,
  unit,
  running,
  defer = false,
}) {
  const built = useMemo(
    () =>
      given
        ? null
        : summarizeRecords({
            records: records || [],
            questions: questions || [],
            window,
            unit,
            status: running ? "running" : undefined,
          }),
    [given, records, questions, window, unit, running],
  );
  const latest = given || built;
  const deferred = useDeferredValue(latest);
  const summary = defer ? deferred : latest;
  const list = useMemo(
    () => chartQuestions(questions, summary),
    [questions, summary],
  );
  const squares = Boolean(
    records?.length && (summary?.total ?? records.length) <= SQUARES_MAX,
  );
  return {
    summary,
    questions: list,
    sample: sampleOf(summary),
    squares,
    unit: unit || summary?.unit || records?.[0]?.unit || "sessions",
  };
}

/**
 * `value`, taken up at most once every `ms` (the latest one when the time
 * comes); at once when `ms` is 0 or `key` changes (a new question or answer
 * in focus).
 */
export function useThrottled(value, ms, key) {
  const [shown, setShown] = useState(value);
  const last = useRef({ at: 0, key });
  useEffect(() => {
    // A new key recomputes now, with the latest value.
    const sameKey = last.current.key === key;
    if (shown === value) {
      if (!sameKey) last.current = { at: Date.now(), key };
      return undefined;
    }
    const take = () => {
      last.current = { at: Date.now(), key };
      setShown(value);
    };
    const wait = ms && sameKey ? last.current.at + ms - Date.now() : 0;
    if (wait <= 0) {
      take();
      return undefined;
    }
    const timer = setTimeout(take, wait);
    return () => clearTimeout(timer);
  }, [value, ms, key, shown]);
  return shown;
}

/** "sessions read" for a sample, "sessions" otherwise. */
export const rowsNoun = (unit, sample, count) => {
  const { noun, plural } = UNITS[unit] || UNITS.sessions;
  const word = count === 1 ? noun : plural;
  return sample?.isSample ? `${word} read` : word;
};

/** "A uniform sample: 1,000 of 25,012 sessions read." */
export function sampleText(sample, unit) {
  if (!sample?.isSample) return "";
  const { plural } = UNITS[unit] || UNITS.sessions;
  return `A uniform sample: ${formatCount(sample.read)} of ${formatCount(sample.population)} ${plural} read, so counts are of the rows read.`;
}

/**
 * The answers to a question for a legend, from the run's counts:
 * [{answer, count, share, shareText, unsure, index}], most common first for a
 * category question (its hues stay with its labels), Yes then No otherwise.
 * `shareText` is the share as the legend shows it: the answers sit side by
 * side, so their shown percents add up (see `formatShares`).
 */
export function legendAnswers(summary, question) {
  if (!question) return [];
  const run = runTally(summary, question);
  const unsure = summary?.unsure?.[question.configId] || {};
  const counts = question.labels.map((answer) => run.byLabel.get(answer) || 0);
  const shown = formatShares(counts, run.answered);
  const entries = question.labels.map((answer, index) => ({
    answer,
    index,
    count: counts[index],
    share: run.answered ? counts[index] / run.answered : 0,
    shareText: shown[index],
    unsure: unsure[answer] || 0,
  }));
  if (isYesNo(question)) return entries;
  return entries.sort((a, b) => b.count - a.count || a.index - b.index);
}

/**
 * Width of an element, kept current as it resizes (640 where unmeasured).
 * The element may mount after the first render (a chart that waits for its
 * question), so every render checks whether it is the one being watched.
 */
export function useWidth(ref) {
  const [width, setWidth] = useState(0);
  const watched = useRef(null);
  const observer = useRef(null);
  useEffect(() => {
    const element = ref.current;
    if (element === watched.current) return;
    observer.current?.disconnect();
    observer.current = null;
    watched.current = element;
    if (!element) return;
    const measure = () =>
      setWidth(element.getBoundingClientRect().width || 640);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    observer.current = new ResizeObserver(measure);
    observer.current.observe(element);
  });
  useEffect(() => () => observer.current?.disconnect(), []);
  return width;
}

/**
 * An ⓘ beside a title: how to read the card, in a tooltip. The icon sits in
 * a focusable span with its own name, so a keyboard reaches the tooltip too.
 */
export function InfoTip({ tip, name }) {
  return (
    <Tooltip title={tip} arrow describeChild>
      <Box
        component="span"
        tabIndex={0}
        aria-label={name}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          flexShrink: 0,
          color: "text.disabled",
          cursor: "help",
          borderRadius: "4px",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
          },
        }}
      >
        <Iconify icon="solar:info-circle-linear" width={13} />
      </Box>
    </Tooltip>
  );
}

InfoTip.propTypes = {
  tip: PropTypes.node.isRequired,
  name: PropTypes.string.isRequired,
};

/**
 * The card a chart sits in: a title, the chart's controls on the right, and
 * the chart. Outside the Insights hub a caption line sits under the title;
 * inside it the card has no caption line, and the caption moves into an ⓘ
 * beside the title. With `onToggle` the title is a disclosure button and the
 * card shows its controls and chart only while `open`.
 */
export function VizCard({
  title,
  caption,
  action,
  children,
  label,
  open,
  onToggle,
}) {
  const { inHub } = useInsightsHub();
  const bodyId = useId();
  const collapsible = typeof onToggle === "function";
  const shown = !collapsible || Boolean(open);
  const name = typeof title === "string" ? title : label || "this chart";
  const heading = collapsible ? (
    <ButtonBase
      onClick={onToggle}
      aria-expanded={shown}
      aria-controls={shown ? bodyId : undefined}
      sx={{
        gap: 0.75,
        ml: -0.5,
        px: 0.5,
        borderRadius: "4px",
        font: "inherit",
        color: "inherit",
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
      }}
    >
      <Box
        component="span"
        sx={{ display: "inline-flex", color: "text.disabled" }}
      >
        <Iconify
          icon={
            shown
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={13}
        />
      </Box>
      {title}
    </ButtonBase>
  ) : (
    title
  );
  return (
    <Box
      component="section"
      aria-label={label || (typeof title === "string" ? title : undefined)}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        px: 2,
        pt: 2,
        pb: shown ? 1.5 : 2,
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems={inHub ? "center" : "flex-start"}
        justifyContent="space-between"
        spacing={2}
        sx={{ mb: shown ? 1.5 : 0 }}
      >
        {inHub ? (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ minWidth: 0 }}
          >
            <Typography variant="m3" component="h2" fontWeight={500}>
              {heading}
            </Typography>
            {caption && <InfoTip tip={caption} name={`About ${name}`} />}
          </Stack>
        ) : (
          <Box sx={{ minWidth: 0 }}>
            <Typography variant="m3" component="h2" fontWeight={500}>
              {heading}
            </Typography>
            {caption && (
              <Typography
                variant="caption"
                color="text.secondary"
                component="p"
                sx={{ m: 0 }}
              >
                {caption}
              </Typography>
            )}
          </Box>
        )}
        {action && shown && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{ flexShrink: 0 }}
          >
            {action}
          </Stack>
        )}
      </Stack>
      {collapsible ? shown && <Box id={bodyId}>{children}</Box> : children}
    </Box>
  );
}

VizCard.propTypes = {
  title: PropTypes.node.isRequired,
  caption: PropTypes.node,
  action: PropTypes.node,
  children: PropTypes.node,
  label: PropTypes.string,
  // A collapsible card: whether it is open, and what toggles it.
  open: PropTypes.bool,
  onToggle: PropTypes.func,
};

/**
 * The colour of `answer` to `question`, from the results' palette. In the hub
 * the answer you want less of is red and the other grey, as on its card.
 */
export function useAnswerColor() {
  const theme = useTheme();
  const { inHub } = useInsightsHub();
  const colorOf = inHub ? problemAnswerColor : answerColor;
  return (question, answer) =>
    colorOf(
      {
        answerType: question?.answerType,
        labels: question?.labels || ["Yes", "No"],
        problemAnswer: question?.problemAnswer,
      },
      answer,
      theme,
    );
}

/**
 * The strong end of the same nominal hue, adapted for the chart surface: deep
 * enough in light mode that text on it reads at 4.5:1 or more.
 */
export const deepColor = (hue, mode = "light") =>
  mode === "dark" ? lighten(hue, 0.3) : darken(hue, 0.5);

// The middle tint's opacity: the first, nearest the mode's usual step, whose
// better ink still reads at 4.5:1. A bright hue (lime, amber) crosses the
// midpoint between the two inks at a different opacity from the others.
// Worked out once per hue and mode, and up front for the palette's answer
// hues, so a chart draws no contrast checks for its fills.
const MID_TINTS = { light: [0.65, 0.6, 0.7], dark: [0.55, 0.6, 0.5] };
const midTints = new Map();
const midTint = (hue, mode) => {
  const key = `${mode} ${hue}`;
  if (!midTints.has(key)) midTints.set(key, findMidTint(hue, mode));
  return midTints.get(key);
};
const findMidTint = (hue, mode) => {
  const { background, text } = dsPalette(mode);
  const reads = (opacity) => {
    const shown = shownOn(alpha(hue, opacity), background.paper);
    return (
      Math.max(
        getContrastRatio(shown, text.primary),
        getContrastRatio(shown, background.paper),
      ) >= 4.5
    );
  };
  const tints = MID_TINTS[mode] ?? MID_TINTS.light;
  return alpha(hue, tints.find(reads) ?? tints[0]);
};
["light", "dark"].forEach((mode) => {
  const { data, dataBrand, text } = dsPalette(mode);
  [...dataBrand, ...data, text.disabled].forEach((hue) => midTint(hue, mode));
});

/**
 * An answer's hue in five steps for a share from 0% to the top of a scale:
 * three tints, the hue itself, then its strong end. Every step carries text
 * at 4.5:1 or more with one of the two theme inks; a tint near the midpoint
 * between them would top out near 4.2:1, so the middle tint steps around it.
 */
export const answerRamp = (hue, mode = "light") => [
  alpha(hue, mode === "dark" ? 0.16 : 0.12),
  alpha(hue, 0.35),
  midTint(hue, mode),
  hue,
  deepColor(hue, mode),
];

/** A quoted answer: “No”. */
export const quoted = (answer) => `“${answer}”`;

export function Swatch({ color, hollow, size = 10, sx, ...rest }) {
  return (
    <Box
      {...rest}
      component="span"
      aria-hidden
      sx={{
        display: "inline-block",
        width: size,
        height: size,
        borderRadius: "2px",
        flexShrink: 0,
        bgcolor: hollow ? "transparent" : color,
        border: hollow ? "1.5px solid" : "none",
        borderColor: color,
        ...sx,
      }}
    />
  );
}

Swatch.propTypes = {
  color: PropTypes.string,
  hollow: PropTypes.bool,
  size: PropTypes.number,
  sx: PropTypes.object,
};
