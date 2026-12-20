import React, { useId } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Stack, Tooltip, Typography } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import { Legend, Swatch } from "src/sections/projects/Insights/parts";

// A topic's sessions as one bar: its length is the sessions, its fill the
// outcomes. A lens that records no outcomes draws a plain bar. Live Topics
// names the outcomes in the project's words (`labels`, the server's
// outcome_labels: "Completed", "Returned" on runs); these are the words
// otherwise.

const OUTCOMES = [
  ["resolved", "Resolved", (s) => s.success.solid],
  ["partial", "Partly", (s) => s.success.border],
  ["escalated", "Escalated", (s) => s.warning.solid],
  ["unresolved", "Unresolved", (s) => s.danger.solid],
];

// One line per colour in "What the colours mean", in the bar's order.
const MEANING = {
  resolved: "Got what they came for",
  partial: "Got part of it",
  escalated: "Handed to a person",
  unresolved: "Left without it, or gave up",
  rest: "The report could not tell",
};
// Live Topics reads every session, not a report, and words each ending as
// the design does.
const LIVE_MEANING = {
  resolved: "The user got what they came for",
  partial: "They got part of it, or had to work around the agent",
  escalated:
    "Handed to a person. Not a failure by itself: some requests should go to a person",
  unresolved: "They left without it",
  rest: "Not enough to tell",
};
// How users feel: its rows are the four feelings, worded as the design's
// key words them.
const FEELINGS = [
  ["Satisfied", "Thanked the agent or left happy"],
  ["Neutral", "No clear feeling either way"],
  ["Confused", "Asked what the agent meant, or repeated themselves"],
  ["Frustrated", "Complained, swore, or gave up angry"],
];

// Live Topics draws Resolved and Partly in lighter greens, so Escalated and
// Unresolved stand out. On a calm row (one that did not get worse) those two
// are lighter too, so only the rows that got worse keep full-strength colour.
const SOFT = {
  light: { resolved: 0.55, partial: 0.24 },
  dark: { resolved: 0.68, partial: 0.36 },
};
const CALM = { escalated: 0.52, unresolved: 0.42 };

function colorOf(theme, id, color, { soft, muted }) {
  const { status } = theme.palette;
  if (soft && (id === "resolved" || id === "partial"))
    return alpha(
      status.success.solid,
      SOFT[theme.palette.mode === "dark" ? "dark" : "light"][id],
    );
  if (muted && CALM[id]) return alpha(color(status), CALM[id]);
  return color(status);
}

function segments(theme, topic, look = {}, labels = null) {
  const { status } = theme.palette;
  const parts = OUTCOMES.map(([id, name, color]) => ({
    id,
    name: labels?.[id] || name,
    color: colorOf(theme, id, color, look),
    count: topic.outcomes?.[id] ?? 0,
  }));
  const rest = topic.sessions - parts.reduce((sum, p) => sum + p.count, 0);
  parts.push({
    id: "rest",
    name: topic.outcomes ? labels?.unclear || "Unclear" : "Sessions",
    color: status.neutral.border,
    count: Math.max(0, rest),
  });
  return parts.map((p) => ({ ...p, share: p.count / (topic.sessions || 1) }));
}

const LEGEND_LABEL = "What the colours mean";

/**
 * The outcomes of all topics, one swatch and share each. Clicking it opens
 * what each colour means. A lens with no outcomes shows no legend; one whose
 * outcomes are all unclear shows Unclear.
 *
 * `live` (live Topics) names the colours without their shares, which the
 * popover and the screen reader still give, and keeps Unclear in the key
 * whenever some sessions are unclear. `labels` names the outcomes in the
 * project's words; the topics' own (`outcomeLabels`) when not given.
 */
export function OutcomeLegend({
  topics,
  soft = false,
  live = false,
  labels = null,
  feel = false,
  feelings = null,
}) {
  const theme = useTheme();
  const popover = usePopover();
  // How users feel: the read's count of each feeling, for its share.
  const feelingsTotal = Object.values(feelings ?? {})
    .map(Number)
    .filter(Number.isFinite)
    .reduce((sum, n) => sum + n, 0);
  const keyId = useId();
  const total = { sessions: 0, outcomes: {} };
  topics.forEach((topic) => {
    total.sessions += topic.sessions;
    OUTCOMES.forEach(([id]) => {
      total.outcomes[id] =
        (total.outcomes[id] ?? 0) + (topic.outcomes?.[id] ?? 0);
    });
  });
  const words =
    labels ?? topics.find((topic) => topic.outcomeLabels)?.outcomeLabels;
  const parts = segments(theme, total, { soft }, words);
  const outcomes = parts.slice(0, 4);
  // With no outcome counted the key shows Unclear (Legend drops empty parts).
  const shown = live || !outcomes.some((p) => p.count > 0) ? parts : outcomes;
  const recorded = topics.some((topic) => topic.outcomes);
  if (!recorded || !shown.some((p) => p.count > 0)) return null;
  const meaning = live ? LIVE_MEANING : MEANING;
  const one = topics.find((topic) => topic.units?.one)?.units.one || "session";
  const intro = `When a ${one} ends, Topics reads the whole conversation and its tool results and picks one ending. Nobody labels them by hand. Open any conversation to see why it got its colour.`;
  const escalated = (words?.escalated || "Escalated").toLowerCase();
  const unresolved = (words?.unresolved || "Unresolved").toLowerCase();
  const endedBadly = `(on Where AI falls short) = ${escalated} + ${unresolved}.`;
  return (
    <>
      <Tooltip title={LEGEND_LABEL} arrow>
        <ButtonBase
          aria-label={LEGEND_LABEL}
          aria-describedby={keyId}
          aria-expanded={Boolean(popover.open)}
          onClick={popover.onOpen}
          sx={{
            borderRadius: "4px",
            px: 0.5,
            py: 0.25,
            "&.Mui-focusVisible": {
              outline: (t) => `2px solid ${t.palette.border.focus}`,
              outlineOffset: 2,
            },
          }}
        >
          {/* The shares, read out after the button's name. */}
          {live ? (
            <>
              <Box component="span" id={keyId} sx={visuallyHidden}>
                {shown
                  .filter((p) => p.count > 0)
                  .map((p) => `${p.name} ${formatPercent(p.share)}`)
                  .join(", ")}
              </Box>
              <Stack
                component="span"
                direction="row"
                aria-hidden
                useFlexGap
                flexWrap="wrap"
                columnGap={1.5}
                rowGap={0.5}
              >
                {shown
                  .filter((p) => p.count > 0)
                  .map((part) => (
                    <Stack
                      key={part.id}
                      component="span"
                      direction="row"
                      spacing={0.75}
                      alignItems="center"
                    >
                      <Swatch color={part.color} size={8} />
                      <Typography variant="caption" color="text.primary">
                        {part.name}
                      </Typography>
                    </Stack>
                  ))}
              </Stack>
            </>
          ) : (
            <Box component="span" id={keyId} sx={{ display: "block" }}>
              <Legend dense segments={shown} />
            </Box>
          )}
        </ButtonBase>
      </Tooltip>
      <CustomPopover
        open={popover.open}
        onClose={popover.onClose}
        arrow="top-right"
      >
        <Stack spacing={1} sx={{ p: 1.5, width: live ? 340 : 260 }}>
          <Typography variant="m3">{LEGEND_LABEL}</Typography>
          {/* Who decides how a session ended. */}
          {live && (
            <Typography variant="s1" color="text.secondary">
              {intro}
            </Typography>
          )}
          {/* Unclear is explained only when some sessions are unclear. */}
          {parts
            .filter((part) => part.id !== "rest" || part.count > 0)
            .map((part) => (
              <Stack
                key={part.id}
                direction="row"
                spacing={1}
                alignItems={live ? "flex-start" : "center"}
              >
                <Swatch color={part.color} />
                <Typography variant="s1" sx={{ fontWeight: 500 }}>
                  {part.name}
                </Typography>
                {live && (
                  <Typography variant="s1" color="text.secondary">
                    {formatPercent(part.share)}
                  </Typography>
                )}
                <Typography variant="s1" color="text.secondary">
                  {meaning[part.id]}
                </Typography>
              </Stack>
            ))}
          {/* How users feel: what each feeling (each row) means, with its
              share of every session where the rows carry it. */}
          {feel && (
            <Stack
              spacing={0.75}
              data-testid="feelings-meaning"
              sx={{ pt: 1, borderTop: "1px solid", borderColor: "divider" }}
            >
              <Typography variant="s1" sx={{ fontWeight: 500 }}>
                The feelings
              </Typography>
              {FEELINGS.map(([name, line]) => {
                const count = Number(feelings?.[name.toLowerCase()]);
                const share =
                  feelingsTotal > 0 && Number.isFinite(count)
                    ? count / feelingsTotal
                    : null;
                return (
                  <Stack
                    key={name}
                    direction="row"
                    spacing={1}
                    alignItems="flex-start"
                  >
                    <Typography variant="s1" sx={{ fontWeight: 500 }}>
                      {name}
                    </Typography>
                    {share !== null && (
                      <Typography variant="s1" color="text.secondary">
                        {formatPercent(share)}
                      </Typography>
                    )}
                    <Typography variant="s1" color="text.secondary">
                      {line}
                    </Typography>
                  </Stack>
                );
              })}
            </Stack>
          )}
          {live && (
            <Typography
              variant="s1"
              color="text.secondary"
              data-testid="ended-badly-meaning"
              sx={{ pt: 1, borderTop: "1px solid", borderColor: "divider" }}
            >
              <Box
                component="span"
                sx={{ fontWeight: 500, color: "text.primary" }}
              >
                Ended badly
              </Box>{" "}
              {endedBadly}
            </Typography>
          )}
        </Stack>
      </CustomPopover>
    </>
  );
}

OutcomeLegend.propTypes = {
  topics: PropTypes.array.isRequired,
  soft: PropTypes.bool,
  live: PropTypes.bool,
  // {resolved, partial, escalated, unresolved, unclear}: the project's words.
  labels: PropTypes.object,
  // How users feel: also say what each feeling (each row) means.
  feel: PropTypes.bool,
  // {satisfied, neutral, confused, frustrated}: the read's counts.
  feelings: PropTypes.object,
};

// A click that opens a new tab or window is left to the row's link.
const isPlainClick = (event) =>
  event &&
  event.button === 0 &&
  !event.metaKey &&
  !event.ctrlKey &&
  !event.shiftKey &&
  !event.altKey;

/**
 * Hovering a segment reads "Topic · Outcome · N sessions (x%)", in the
 * project's own unit ("N runs": `units`, else the topic's own); clicking one
 * calls `onOpen(topic)` in place of the surrounding row link. `soft` draws the
 * greens lighter; `muted` also draws Escalated and Unresolved lighter, for a
 * row that did not get worse. Neither changes what the bar reads out.
 * `labels` names the outcomes in the project's words, else the topic's own
 * (`outcomeLabels`).
 */
export default function OutcomeBar({
  topic,
  max,
  onOpen,
  soft = false,
  muted = false,
  labels = null,
  units = null,
  dense = false,
}) {
  const theme = useTheme();
  // A small bar (the Table's) keeps each segment to its share: a 1px floor
  // and gap, so a small topic that is mostly red reads mostly red. The
  // floors are written in px: the theme reads a bare 1 as 100%, which drew
  // every segment as wide as the whole bar.
  const floor = dense ? "1px" : "4px";
  // A plain bar has one segment, so the topic name is its label.
  const plain = !topic.outcomes;
  const words = labels ?? topic.outcomeLabels;
  const parts = segments(theme, topic, { soft, muted }, words).map((part) =>
    plain && part.id === "rest" ? { ...part, name: topic.name } : part,
  );
  const visible = parts.filter((p) => p.count > 0);
  const many = units?.many || topic.units?.many || "sessions";
  return (
    <Box
      role="img"
      aria-label={visible
        .map((p) => p.name + " " + formatPercent(p.share))
        .join(", ")}
      data-tone={muted ? "calm" : undefined}
      sx={{
        width: `${(100 * topic.sessions) / max}%`,
        minWidth: dense ? "2px" : "8px",
        display: "flex",
        gap: dense ? "1px" : "2px",
        height: dense ? 8 : 10,
        // Never drawn over the next column.
        overflow: "hidden",
      }}
    >
      {visible.map((part) => (
        <Tooltip
          describeChild
          arrow
          key={part.id}
          title={`${plain ? "" : topic.name + " · "}${part.name} · ${formatCount(part.count)} ${many} (${formatPercent(part.share)})`}
        >
          <Box
            onClick={
              onOpen
                ? (event) => {
                    if (!isPlainClick(event)) return;
                    event.preventDefault();
                    onOpen(topic);
                  }
                : undefined
            }
            sx={{
              flexGrow: part.share,
              flexBasis: 0,
              minWidth: floor,
              bgcolor: part.color,
              borderRadius: "3px",
              cursor: onOpen ? "pointer" : "default",
              "&:hover": { opacity: 0.85 },
            }}
          />
        </Tooltip>
      ))}
    </Box>
  );
}

OutcomeBar.propTypes = {
  topic: PropTypes.object.isRequired,
  max: PropTypes.number.isRequired,
  onOpen: PropTypes.func,
  soft: PropTypes.bool,
  muted: PropTypes.bool,
  // {resolved, partial, escalated, unresolved, unclear}: the project's words.
  labels: PropTypes.object,
  // {one, many}: what the project counts.
  units: PropTypes.object,
  // The Table's small bar: segments keep to their shares.
  dense: PropTypes.bool,
};
