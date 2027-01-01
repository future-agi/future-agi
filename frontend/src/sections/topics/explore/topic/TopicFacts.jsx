import React from "react";
import PropTypes from "prop-types";
import { Box, Chip, Stack, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { metric, shortDay } from "../exploreModel";
import { CHIP_LABELS, chipTip } from "../live/liveModel";
import { isUnsorted } from "./topicChips";

// Under the topic's name: three plain facts (live, how many sessions and
// their share of traffic, since when), then at most two state chips. The
// facts are neutral pills; only the state chips take a colour.

// The header says what kind of topic this is, never how it moved (the
// metric strip shows that). At most one of these shows, the first that
// applies. A topic still sorting also says where it came from; then
// whether an alert watches it.
// eslint-disable-next-line react-refresh/only-export-components
export const FLAGS = [
  [
    "silent_failure",
    CHIP_LABELS.silent_failure,
    // What users did, not how the sessions ended: they may all end well.
    "Users struggle here with few or no errors logged, so mostly behaviour shows the problem",
  ],
  ["new", "New", null],
  [
    "no_tool",
    "No tool",
    "Users ask for it, but the agent has no tool that can do it",
  ],
];
// eslint-disable-next-line react-refresh/only-export-components
export const ORIGINS = {
  // Not "From Insights": every topic is in Insights, the hub's own name.
  from_reports: "From a report",
  from_review: "From review",
  from_ask: "From Ask",
};
// eslint-disable-next-line react-refresh/only-export-components
export const MAX_CHIPS = 2;

/** Whether the topic's past sessions are still being sorted into it. */
// eslint-disable-next-line react-refresh/only-export-components
export const isSorting = (topic) =>
  Boolean(topic?.sorting) || (topic?.chips ?? []).includes("sorting");

/** Whether an alert watches the topic now: a muted or disabled one does not. */
// eslint-disable-next-line react-refresh/only-export-components
export const alertOn = (alert) =>
  Boolean(alert) && (alert.status ?? "on") === "on";

// `silentTip` words the Few errors chip from what users did ("Few or no
// errors in Error Feed, but 38% of users asked again"); without one it keeps
// the general words. `units` is the project's word for its units, many.
// eslint-disable-next-line react-refresh/only-export-components
export function headerChips(
  topic,
  alert,
  { silentTip = null, units = "sessions" } = {},
) {
  const chips = topic?.chips ?? [];
  const has = (id) =>
    chips.includes(id) ||
    (id === "silent_failure" && topic?.silent_failure === true);
  const found = [];
  // A topic nothing could be sorted into says so first, as an added topic
  // still sorting shows its Sorting chip here.
  if (isUnsorted(topic))
    found.push({
      id: "unsorted",
      label: "Couldn't sort",
      tip: chipTip("unsorted", units),
    });
  const flag = FLAGS.find(([id]) => has(id));
  if (flag) {
    const [id, label, tip] = flag;
    const since = Number.isFinite(Date.parse(topic.first_seen_at))
      ? `First seen ${shortDay(topic.first_seen_at)}`
      : null;
    const words =
      id === "new"
        ? since
        : id === "silent_failure" && silentTip
          ? `${silentTip}. Silent failure: ${tip.charAt(0).toLowerCase()}${tip.slice(1)}.`
          : tip;
    found.push({ id, label, tip: words });
  }
  if (isSorting(topic)) {
    found.push({
      id: "sorting",
      label: "Sorting 30 days",
      tip: "The last 30 days are still being sorted into this topic",
    });
    const origin = chips.find((id) => ORIGINS[id]);
    if (origin) found.push({ id: origin, label: ORIGINS[origin], tip: null });
  }
  if (alertOn(alert))
    found.push({
      id: "alert",
      label: "Alert on",
      tip: "An alert watches this topic",
      color: "info",
      icon: "solar:bell-linear",
    });
  return found.slice(0, MAX_CHIPS);
}

/**
 * The facts row: "Live" while Topics sorts new sessions into this topic,
 * "12,480 sessions · 7% of traffic", "Since Nov 2", then the state chips
 * (`chips`, from headerChips). The "Alert on" chip opens the alert editor
 * through `onAlert`, when given. A project that reads a share of its units
 * by its setting (`coverageRate` under 1) says so beside the count.
 */
export default function TopicFacts({
  topic,
  configStatus,
  coverageRate,
  units = "sessions",
  chips = [],
  onAlert,
}) {
  const facts = [];
  // A topic nothing could be sorted into never fills, so it is not live
  // (its Couldn't sort chip, from headerChips, says why).
  if (
    configStatus === "live" &&
    !isSorting(topic) &&
    !isUnsorted(topic) &&
    !topic.hidden
  )
    facts.push({
      id: "live",
      label: "Live",
      tip: `Live: new ${units} land within ~10 min`,
      live: true,
    });
  if (topic.sessions > 0) {
    const share = Number.isFinite(topic.share)
      ? ` · ${metric(topic.share, "pct")} of traffic`
      : "";
    const sampled = coverageRate < 1;
    facts.push({
      id: "sessions",
      label: `${formatCount(topic.sessions)} ${units}${share}`,
      tip: `Share of ${sampled ? `the ${units} Topics read` : `all ${units}`} in this time range`,
    });
    if (sampled)
      facts.push({
        id: "read",
        label: `${metric(coverageRate, "pct")} of ${units} read`,
        tip: `Topics reads ${metric(coverageRate, "pct")} of this project's ${units}, by its setting. The counts and costs on this page are of those.`,
      });
  }
  if (Number.isFinite(Date.parse(topic.first_seen_at)))
    facts.push({
      id: "since",
      label: `Since ${shortDay(topic.first_seen_at)}`,
      tip: "When this topic was first seen",
    });
  if (!facts.length && !chips.length) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.75}
      flexWrap="wrap"
      data-testid="topic-facts"
    >
      {facts.map((fact) => (
        <Tooltip key={fact.id} title={fact.tip} arrow describeChild>
          <Chip
            size="small"
            variant="outlined"
            label={fact.label}
            icon={
              fact.live ? (
                <Box
                  component="span"
                  aria-hidden="true"
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor: "success.main",
                  }}
                />
              ) : undefined
            }
            sx={{
              fontVariantNumeric: "tabular-nums",
              ...(fact.live && { color: "success.main" }),
            }}
          />
        </Tooltip>
      ))}
      {chips.map((chip) => {
        const opens = chip.id === "alert" && Boolean(onAlert);
        const tip = opens ? `${chip.tip}. Click to see it.` : chip.tip || "";
        return (
          <Tooltip key={chip.id} title={tip} arrow describeChild>
            <Chip
              size="small"
              label={chip.label}
              color={chip.color}
              icon={
                chip.icon ? <Iconify icon={chip.icon} width={13} /> : undefined
              }
              {...(opens ? { onClick: onAlert, clickable: true } : {})}
            />
          </Tooltip>
        );
      })}
    </Stack>
  );
}
TopicFacts.propTypes = {
  topic: PropTypes.shape({
    sessions: PropTypes.number,
    share: PropTypes.number,
    first_seen_at: PropTypes.string,
    hidden: PropTypes.bool,
    sorting: PropTypes.object,
    chips: PropTypes.arrayOf(PropTypes.string),
  }).isRequired,
  // The project's Topics status (off, previewing, backfilling, live,
  // paused_credits).
  configStatus: PropTypes.string,
  // The share of the project's units Topics reads, 0 to 1 (its setting).
  coverageRate: PropTypes.number,
  // The project's unit, many ("sessions", "runs", "calls").
  units: PropTypes.string,
  chips: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      tip: PropTypes.string,
      color: PropTypes.string,
      icon: PropTypes.string,
    }),
  ),
  onAlert: PropTypes.func,
};
